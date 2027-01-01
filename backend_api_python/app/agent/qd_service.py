# -*- coding: utf-8 -*-
"""QDAgentService —— 对外服务门面（一步到位对接层）。

职责：
  1. 会话管理：session_id → QDAgent（多轮上下文天然延续 mimoagent messages）
  2. 模型构建：mimoagent models 三协议原生（OpenAI 兼容端点走 chat 协议）
  3. 自动预取（v2 功能对账承诺）：run 前把记忆近史 + RAG 命中拼进任务上下文，
     与旧注入管线体验等价；知识检索组件 `rag.knowledge.search_knowledge` 可按需
     在 `code_call` 中调用（不注册为直调工具）
  4. 兼容收口：chat() 返回带 .content 的对象（message_queue/cli 的既有契约）

对外入口契约不变：flask_app（Web 路由/SSE）、cli、message_queue、cron
都从 agent.py 拿 `agent` 对象调 chat()/run_agent()。
"""
from __future__ import annotations
from .tools._provider import _SKILL_DISPATCH_TOOL

import asyncio
import logging
import os
import re
import threading
from collections import OrderedDict
from typing import Any, Dict, Optional

from .runtime.env import get_environment

from .qd_config import QDAgentConfig
# 钩子符号的归属是 qd_hooks；此前经 qd_agent 转出，且 try/except 两侧是同一句
# 相对导入（永不可达的兼容分支）—— 直连单一源。
from .qd_hooks import (bind_run_session, register_run_hooks, unregister_run_hooks,
                       _hooks_now)
from .qd_config import is_transient_control, _safe_env_int as _safe_env_int, _safe_env_float as _safe_env_float
from .chain.run_status import RunStatus  # run 终态单源（P1-1 停止判定）
from .prompts import load_prompt as _load_prompt
from .session_names import normalize_session_id
from .utils.env_helpers import _warn_once

logger = logging.getLogger(__name__)
_MEM_FAILS = {"n": 0}  # M6：记忆写入失败计数（配合周期性重告警，防 DB 长故障期静默丢历史）
_MEM_READ_FAILS = {"n": 0}  # P1-5（2026-12-14）：记忆读侧失败计数（与写侧对称，防读侧静默丢历史）


def _mem_read(name: str, coro, default=None):
    """P1-5（2026-12-14）：读侧 asyncio.run 包装——失败计 _MEM_READ_FAILS、
    周期重告警，对称 _MEM_FAILS 写侧；返回 default 保 fail-open 语义。"""
    try:
        return asyncio.run(coro)
    except Exception as e:
        _MEM_READ_FAILS["n"] += 1
        if _MEM_READ_FAILS["n"] % 50 == 0:   # 每 50 次重告警（防长故障期静默）
            logger.warning("[mem-read] %s 读侧已连续失败 %d 次（最近: %s）",
                          name, _MEM_READ_FAILS["n"], e)
        return default


_SUBJECT_CODE_RE_CACHE = {"epoch": -1, "re": None}


def _subject_code_re():
    """标的代码正则（B2 修复 2026-12-26）：聚合各域卡片 `subject.code_pattern`。

    旧实现硬编码 A 股 6 位代码形态在 `qd_*.py`；现由卡片声明、框架只做通用合并
    （按注册表 epoch 缓存）。没有卡片声明 ⇒ None。
    """
    try:
        from .domain_profiles import epoch, load_profile, registered_domains
        ep = epoch()
    except Exception:
        return None
    if _SUBJECT_CODE_RE_CACHE.get("epoch") == ep:
        return _SUBJECT_CODE_RE_CACHE.get("re")
    pats = []
    for dom in registered_domains():
        try:
            prof = load_profile(dom)
        except Exception:
            continue
        subj = getattr(prof, "subject", None)
        pat = str(getattr(subj, "code_pattern", "") or "").strip()
        if pat:
            pats.append(pat)
    rx = None
    if pats:
        try:
            rx = re.compile("|".join("(?:%s)" % p for p in pats))
        except re.error:
            rx = None
    _SUBJECT_CODE_RE_CACHE.update(epoch=ep, re=rx)
    return rx


def _relevance(query: str, text: str) -> int:
    """粗相关度：query 的词/中文二元组在 text 中的命中数（预取防污染闸门）。

    P0-b（2026-12-03）代码硬约束：query 含标的代码（域卡片 subject.code_pattern）时，
    text 必须**完整含至少一个** query 中的代码，否则直接 0 分。背景：二元组（"30""24"
    "防守""进攻"）在无关历史里也极易凑满 2 分闸门——实测 trace 10691，含代码
    提问时旧播报/旧结论被误注入；问某只票时，只有真正谈过同一只票的历史
    才算相关（代码完整匹配是必要条件，不单独充分，仍需二元组 ≥2）。无代码
    query 行为与旧版完全一致。数字边界用前后非数字断言："3003240" 不算
    含 "300324"。"""
    q = (query or "").lower()
    t = (text or "").lower()
    if not q or not t:
        return 0
    _rx = _subject_code_re()
    codes = {m.group(0) for m in _rx.finditer(q)} if _rx is not None else set()
    if codes and not any(
            re.search(r"(?<!\d)%s(?!\d)" % re.escape(c), t) for c in codes):
        return 0
    keys = {q[i:i + 2] for i in range(max(0, len(q) - 1))} | {w for w in q.split() if len(w) >= 2}
    return sum(1 for k in keys if k in t)


# 句子/行边界字符（按优先级从高到低）：换行 > 句末 > 分句 > 逗号
_BOUNDARY_CHARS = "\n。！？；"


def _mask_excerpt(text: str) -> str:
    """前端经验捕获：正文脱敏 + 定长截断（不落全文，避免复制技能/会话原文）。"""
    from .utils.mask import mask_text
    try:
        limit = max(40, _safe_env_int("QD_CAPTURE_EXCERPT_CHARS", 240))
    except (TypeError, ValueError):
        limit = 240
    return mask_text(str(text or ""))[:limit]


# 指代/追问词面（T3① 补码闸门）：只有这类问句才允许把上一轮标的码拼进检索 query。
# 【2026-12-24 用户实证】`写一段跑马灯代码并运行` 被拼成 `…（标的 002292）`
#   ⇒ RAG/FTS 与记忆检索按股票口径召回，整轮被跨域污染。根因：旧判据只有
#   「无 6 位码 ∧ resolver 未解析」，把**与股票无关的新问句**也当成指代追问。
# 2026-12-28（去领域耦合，约束第 2 条）：本文件只留**域中性**指代/追问词；
# 实体专属说法（"该股/这只/那个股"…）由卡片 `policy.followup_reference_words`
# 声明，框架跨卡聚合成并集（范式同 `_subject_code_re` 聚合 `subject.code_pattern`）。
_FOLLOWUP_CORE_RE = re.compile(
    r"它|上面|刚才|之前|上轮|再|继续|接着|还有呢|怎么样|如何|还能|还会|能否"
)
_FOLLOWUP_RE_CACHE = {"epoch": -1, "re": _FOLLOWUP_CORE_RE}


def _followup_re():
    """指代/追问词正则 = 域中性核心词 ∪ 各卡片 `policy.followup_reference_words`。

    按注册表 epoch 缓存（同 `_subject_code_re`）；无卡片声明 ⇒ 只有核心词，
    行为退化为"只认中性指代"（宁可不补码，也不跨标的污染检索）。
    """
    try:
        from .domain_profiles import epoch, load_profile, registered_domains
        ep = epoch()
    except Exception:
        return _FOLLOWUP_CORE_RE
    if _FOLLOWUP_RE_CACHE.get("epoch") == ep:
        return _FOLLOWUP_RE_CACHE.get("re") or _FOLLOWUP_CORE_RE
    pats = []
    for dom in registered_domains():
        try:
            pol = getattr(load_profile(dom), "policy", None) or {}
        except Exception:
            continue
        w = str((pol or {}).get("followup_reference_words") or "").strip()
        if w:
            pats.append(w)
    rx = _FOLLOWUP_CORE_RE
    if pats:
        try:
            rx = re.compile("|".join([_FOLLOWUP_CORE_RE.pattern]
                                     + ["(?:%s)" % p for p in pats]))
        except re.error:
            rx = _FOLLOWUP_CORE_RE     # 卡片给了坏正则 ⇒ 退回核心词（不阻断主链）
    _FOLLOWUP_RE_CACHE.update(epoch=ep, re=rx)
    return rx


def _followup_allows_code(message: str) -> bool:
    """本问句是否「指代/追问」——是才允许补上一轮标的码。

    两道闸（缺一不可）：
      ① 域闸：分类器判出的域必须是 `NO_DOMAIN`（未判出域）或卡片声明了
         `policy.followup_code_patch=True` 的域（B2 修复 2026-12-26：旧硬编码
         finance 改为卡片声明；其它具体域直接拒绝——跑马灯类代码任务在这里被挡）。
      ② 词面闸：问句须含指代/追问词（"它/再分析/继续…"；实体专属说法如"那只/该股"
         由卡片 `policy.followup_reference_words` 声明）。新问句即使属于
         同类域（"明天买什么股?"）也不补码——那是全市场筛选，不是问上一只票。
    分类器异常按"不放行"处理（宁可不补，也不能跨标的污染检索）。
    """
    if not message:
        return False
    try:
        from .routing import NO_DOMAIN
        from .chain.claims import classify_domain
        dom = str(classify_domain(str(message), "") or "")
    except Exception:
        return False
    if dom and dom != NO_DOMAIN:
        try:
            from .domain_profiles import load_profile
            _pol = getattr(load_profile(dom), "policy", None) or {}
            if not bool(_pol.get("followup_code_patch")):
                return False
        except Exception:
            return False
    return bool(_followup_re().search(message))


_LT_MEM_HEAD = "[长期记忆·需本轮复核]"


def _long_term_memory_block(memory, message: str, cap: int = 200) -> tuple[str, dict]:
    """长期记忆单段（W-25，2026-12-26）：只检索跨会话 `long_term_memory`，**不带会话近史**。

    【为什么只补这一段】2026-12-26 删 `[PLANNER_ONLY]` 链路时把 memory 块整体移除：
    会话近史本来就在 `agent.messages` 里（无需二次注入），但 `long_term_memory` 的
    跨会话偏好/事实**没有任何替代通道** ⇒ 这是纯降智残留，故单独补回。
    与 `cards/memory_loop` 不重复：那边读 traces 的事故教训，这里读用户长期偏好。

    闸门沿用旧实现同口径：逐条 `_relevance(message, content) >= 2`（防文不对题），
    总长 ≤ cap 字符（默认 200，见主报告 §13.3 的"记忆注入准入门槛"）。
    fail-open：无 memory / 检索异常 / 无命中 都返回 ("", {"injected": False, ...})。
    """
    if memory is None:
        return "", {"kind": "long_term_memory", "injected": False, "chars": 0,
                    "reason": "memory 未构造"}
    try:
        rows = _mem_read("lt_search",
                         memory.search(message, limit=3, session_id="long_term_memory"),
                         []) or []
    except Exception as e:  # noqa: BLE001 —— 读侧 fail-open
        return "", {"kind": "long_term_memory", "injected": False, "chars": 0,
                    "reason": f"长期记忆读取异常（fail-open）: {e}"}
    lines: list[str] = []
    total = 0
    for r in rows[:3]:
        c = str((r or {}).get("content") or "")
        if not c or _relevance(message, c) < 2:
            continue
        piece = "- " + _clip(c, 120)
        if total + len(piece) > cap:
            break
        lines.append(piece)
        total += len(piece)
    if not lines:
        return "", {"kind": "long_term_memory", "injected": False, "chars": 0,
                    "reason": f"无相关长期记忆（候选 {len(rows)} 条，均未过相关度闸）"}
    text = _LT_MEM_HEAD + "\n" + "\n".join(lines)
    return text, {"kind": "long_term_memory", "injected": True, "chars": len(text),
                  "reason": f"跨会话长期记忆命中 {len(lines)} 条（相关度≥2）"}


def _rag_block(retriever, message: str, session_id: str = "", memory=None,
               resolve_info: Optional[dict] = None) -> tuple[str, dict, dict]:
    """RAG 命中块（intent 信号沿用 RAG 层过滤决策，不替 RAG 做判断）。

    检索器宽松路由（如聊天历史 FTS）会捞回无关文档，逐条相关度<2 丢弃。
    fail-open 任何异常返回 ("",{},None)。

    P0-b（2026-12-03）聊天历史路由两条硬约束：
      ① **session 限定**：source=chat_history 的文档若非本 session 产物直接丢弃。
        ChatHistoryRetriever.search 走 session=all 全库召回（实测日志 2026-12-03
        16:23 `搜索'300324该如何防守?如何进攻?' → 3 条 (session=all)`），跨
        session 的旧结论与本轮问题无因果，全部丢弃（不在 retrieve 层传 filter：
        filter 会同步传给 vector/keyword 路线，其文档无 session_id 元数据会
        被整体误杀，故在本层后过滤）。
      ② **时间戳信封**：保留的历史条目必须带时间戳前缀并标注「非本轮数据」——
        模型可辨新旧，且明确历史数字不得作为结论证据（数字纪律）。
    """
    if retriever is None:
        return "", {"kind": "rag", "injected": False, "chars": 0,
                    "reason": "retriever 未构造"}, None
    # T3①（2026-12-15 指代追问检索改写）：**仅指代追问**才补会话历史最近标的码
    # （"那只股票"/"再分析"），否则补码会跨标的污染检索。
    # 判据 = 无 6 位标的码 **且** resolver 未解析出实体 **且** `_followup_allows_code`
    # （域闸 + 指代词面闸，2026-12-24 补：旧判据漏掉"新问句"这一种，跑马灯问句被
    # 拼上上一轮标的码 ⇒ 检索按股票口径跑偏）。
    # 实测 2026-12-20："分析惠威科技"已被解析成 002888，旧实现只判"无 6 位码"，
    # 仍从历史取到上一标的 600376 拼进查询 ⇒ 3 条召回全部跑偏。
    _rag_query = message
    # 2026-12-28 去领域耦合：标的代码形态由卡片 `subject.code_pattern` 聚合（原硬编码 6 位数字）
    _subj_rx = _subject_code_re()
    _has_code = bool(_subj_rx.search(message or "")) if _subj_rx is not None else False
    _resolved_code = str((resolve_info or {}).get("entity_code") or "").strip()
    if (memory is not None and not _has_code and not _resolved_code
            and _followup_allows_code(message)):
        try:
            _hist = _mem_read("hist", memory.get_history(session_id, limit=6)) or []
            _hist_text = " ".join(
                str(getattr(m, "content", "") or "") for m in _hist)
            _codes = ([m.group(1) if (m.groups() or [None])[0] else m.group(0)
                       for m in _subj_rx.finditer(_hist_text)]
                      if _subj_rx is not None else [])
            if _codes:
                _rag_query = message + "（标的 " + _codes[-1] + "）"
        except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
            _warn_once("qd_service.py:294", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
    try:
        docs = _mem_read("rag", retriever.retrieve(_rag_query, top_k=3, intent=""), [])
        if not docs:
            return "", {"kind": "rag", "injected": False, "chars": 0,
                        "reason": "召回为空"}, None
        lines, kept, dropped, cross_session = [], 0, 0, 0
        for d in docs:
            if not isinstance(d, dict):
                continue
            meta = d.get("metadata") or {}
            content = str(d.get('content', ''))
            if str(meta.get("source") or "") == "chat_history":
                #  ①：跨 session 的聊天历史不注入
                if str(meta.get("session_id") or "") != str(session_id or ""):
                    cross_session += 1
                    dropped += 1
                    continue
                #  ②：本 session 历史条目带时间戳信封（非本轮数据声明）
                _date = str(meta.get("date") or "").strip()
                _stamp = _date[:16] if _date else ""
                content = f"[历史会话·{_stamp}·非本轮数据] {content}" if _stamp \
                    else f"[历史会话·非本轮数据] {content}"
            # 过滤与检索同口径：用 _rag_query（可能含补的标的码），否则裸指代
            # 追问"再分析一下"召回命中、却按原句打分≈1 < 闸门 2 ⇒ 自己扔掉。
            sc = _relevance(_rag_query, content)
            if sc >= 2:
                lines.append(f"- {_clip(content, 300)}")
                kept += 1
            else:
                dropped += 1
        if not lines:
            return "", {"kind": "rag", "injected": False, "chars": 0,
                        "relevance": kept,
                        "reason": (f"召回 {len(docs)} 条，弃 {dropped} 条（相关度<2"
                                   f"+跨session {cross_session}）")}, None
        txt = "\n".join(lines)
        _reason = (f"召回 {len(docs)} 条，留 {kept} 条/弃 {dropped} 条（相关度<2"
                   f"，其中跨session历史弃 {cross_session} 条）")
        return "[参考资料]\n" + txt, {
            "kind": "rag", "injected": True,
            "chars": sum(len(x) for x in lines),
            "relevance": kept,
            "reason": _reason,
        }, {"kind": "rag", "text": txt, "chars": sum(len(x) for x in lines),
            "source_ref": f"rag:top{len(docs)}"}
    except Exception as e:
        return "", {"kind": "rag", "injected": False, "chars": 0,
                    "reason": f"检索异常（fail-open）: {e}"}, None


def _domain_blocks(dom: str, resolve_info: Optional[dict]) -> tuple[str, dict]:
    """归一"注入块所属域"并取组合根块表（A1/A2 消 `if _dom == "finance"`）。

    域来源顺序（相对旧门 `_dom == "finance" or entity_code`，**只差一处**）：
      1. 实体解析给出的域（`resolvers/bridge.resolve` 已按 entity_type 倒推）；
      2. 有 entity_code 但域为空时，按实体类型经卡片注册表倒推（`kind_to_domain`）——
         这正是旧门里 entity_code 放行的那些请求（实体只可能来自有卡片的域）。
    差异（P1-2 口径，2026-12-19）：域名非空但**无块表**（未注册域/卡片未声明
    wiring 块）时返回 `(域名, {})`，调用方跳过全部域块并记 debug 日志——
    不再像旧门那样把空域/未知域当 finance 兜底（空域不冒充金融域）。
    未注册域/空域**不报错、不注入**（缺席语义）。

    Returns:
        (域名, {块名: 可调用})。块名口径见 `domain_packs/wiring.PACK_BINDINGS`
        （market_rules / discipline / prob_contract / pup_inject）。
    """
    name = str(dom or "").strip().lower()
    if not name and (resolve_info or {}).get("entity_code"):
        try:
            from .domain_profiles import kind_to_domain
            name = str(kind_to_domain(
                str((resolve_info or {}).get("entity_type") or "")) or "")
        except Exception:
            name = ""
    if not name:
        return "", {}
    try:
        from .domain_packs import wiring
        _blocks = wiring.blocks(name)
    except Exception:
        _blocks = {}
    if not _blocks:
        logger.debug("[prefetch] 域 %s 无块表（未注册/未声明），跳过域注入块", name)
    return name, _blocks


def _entity_codes(text: str, dom: str) -> list:
    """按域卡片 `subject.code_pattern` 抽标的代码（多标的 p_up 注入循环用）。

    代码形态（A 股 6 位）是**域知识**，住 `domain_profiles/<dom>` 的
    `subject.code_pattern`（与旧框架字面量同值，行为不变）；无卡片 / 无 subject
    段 ⇒ 返回 `[]`，调用方退回实体解析给出的单代码（不猜）。
    """
    try:
        from .domain_profiles import load_profile
        subj = load_profile(dom).subject
        pat = str(getattr(subj, "code_pattern", "") or "") if subj is not None else ""
    except Exception:
        return []
    if not pat:
        return []
    import re as _re
    try:
        return _re.findall(pat, text or "")
    except Exception:
        return []


def _capture_sha(text: str) -> str:
    """前端经验捕获：对**脱敏前全文**算 hash —— 截断后的 hash 会随截断位漂移。"""
    import hashlib
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:32]


def _clip(text: str, limit: int) -> str:
    """按 limit 截断，但**落在句子/行边界**上，不盲切。

    为什么改（2026-10-17 审计 I2a）：近史/参考资料原先用裸 `[:200]`/`[:300]`
    硬切，实测三条近史全部断在句子中间（"不建议在分歧转一"、"行情快照
    （2026-10-1"、"## 一、"）——断句残片进上下文，模型读着费 token 还容易
    把半句话当事实引用。切点优先取 ≤limit 的最后一个边界字符；前半段内
    一个边界都没有（罕见：无标点长串）才退化为硬切。
    """
    s = str(text or "")
    if len(s) <= limit:
        return s
    window = s[:limit]
    for ch in _BOUNDARY_CHARS:
        i = window.rfind(ch)
        if i >= limit // 2:          # 边界太靠前（前半段都没有）就换下一个字符
            return window[:i + 1]
    return window                    # 无可用边界：硬切（保持原上限语义）


def _first_paragraph(text: str, limit: int = 600) -> str:
    """取首个空行之前的首段（行内空白折叠），作为无 ## 结构技能的降级引导段。

    只在技能正文**没有任何 ## 标题**时才用——有结构时一律走 `_skill_block` 的
    首个 ## 段抽取（更贴近"使用场景"）。本函数是最后保底，**绝不盲截整篇**。
    """
    s = (text or "").strip()
    if not s:
        return ""
    para = re.split(r"\n\s*\n", s, maxsplit=1)[0].strip()
    para = re.sub(r"\s+", " ", para)
    return para[:limit]


def _should_store_assistant(text: str) -> bool:
    """本轮回复是否入会话记忆（best-effort 写侧闸门）。

    2026-10-14：预算熔断/步数耗尽/空回复/溯源拦截等**瞬态控制文案**会被
    `agent.run()` 当作 message 原样返回；若照旧落 `assistant` 记忆，下一轮预取
    又把它注回上下文 ⇒ 跨轮污染（实测 002866 全字段「未获取」的成因之一）。
    故只有**非空且非瞬态控制**的文本才写库。
    """
    return bool((text or "").strip()) and not is_transient_control(text)


# 技能选择（重写：词典分 + 范围信号 + 意图信号）
# 【原实现的缺陷·实测取证】纯中文二元组词典匹配，阈值 2 ⇒ 5 条典型问法里只有
# 2 条命中："帮我分析一下贵州茅台" 只得 1 分（技能描述里没有"茅台"），
# "帮我查一下平安银行现在多少钱" 得 0 分 —— 最日常的问法反而注入不了技能，
# 而"今天买什么股票好"因问法与描述字面重合度高反而能命中。命中与否取决于
# 用户措辞，不由语义决定 ⇒ 技能自动注入近似随机。
# 【修法】加两条**确定性**信号，都不需要 LLM：
#   ① 范围信号：由 resolvers 解析出的**标的**决定——有标的 → 个股类技能加分；
#      无标的 → 全市场筛选类技能加分（这条正是"贵州茅台"类问法缺的那 2 分）。
#   ② 意图信号：query 里的动作词（分析/查询/策略）与技能描述里的同类词对应加分。
#   ③ 历史权重乘子（G）**已摘除**（阶段 5，§14.3）：排序保持纯确定性，不乘权重。
#      数据源现状（2026-12-28 P0-2）：`qd_agent_weights.layer='skill'` 的 n=0 已在
#      **信号端**修好（skill 子节点继承根节点 expect 口径判定，见 evaluator._judge_correct
#      / store.update_skill_verify），该层现由 skill_brewer.maybe_revise 消费；
#      版本级影子链 qd_skill_feedback 已按方案 A **下线写/读侧**（读口零调用方），
#      排序暂不消费版本级反馈（属待接线缺口，重启需按 §6.4/§6.5 重建，勿复活死代码）。
#      旧治理链（evaluator 写入 / skill_brewer.maybe_revise / weight_hints
#      其余层）保留不动（tool 层已于 2026-12-24 退役，weight_hints 现存
#      skill/chain/domain/domain_calib）。
#      本函数（关键词回落路径）回归纯确定性：注入阈值看本函数的原始分。
# B2 修复 2026-12-26：技能匹配的范围/意图词表移到域卡片
# （policy.skill_scope_terms / skill_intent_rules），框架只做跨卡聚合 + 缓存。
_SKILL_SIGNALS_CACHE: dict = {"epoch": -1, "single": (), "screen": (), "rules": ()}


def _skill_signals():
    """聚合各域卡片声明的技能匹配信号（按注册表 epoch 缓存）。

    Returns: (single_terms: tuple, screen_terms: tuple,
              rules: tuple[(re.Pattern, re.Pattern, int)])
    """
    try:
        from .domain_profiles import epoch, load_profile, registered_domains
        ep = epoch()
    except Exception:
        return (), (), ()
    if _SKILL_SIGNALS_CACHE.get("epoch") == ep:
        return (_SKILL_SIGNALS_CACHE["single"], _SKILL_SIGNALS_CACHE["screen"],
                _SKILL_SIGNALS_CACHE["rules"])
    single: list = []
    screen: list = []
    rules: list = []
    for dom in registered_domains():
        try:
            prof = load_profile(dom)
        except Exception:
            continue
        pol = getattr(prof, "policy", None) or {}
        scope = pol.get("skill_scope_terms") or {}
        if hasattr(scope, "get"):
            for w in (scope.get("single") or ()):
                s = str(w or "").strip()
                if s and s not in single:
                    single.append(s)
            for w in (scope.get("screen") or ()):
                s = str(w or "").strip()
                if s and s not in screen:
                    screen.append(s)
        rx = pol.get("skill_intent_rules") or ()
        if isinstance(rx, (list, tuple)):
            for item in rx:
                try:
                    q_s, d_s, add = item
                    rules.append((re.compile(str(q_s)), re.compile(str(d_s)), int(add)))
                except Exception:
                    continue
    out = (tuple(single), tuple(screen), tuple(rules))
    _SKILL_SIGNALS_CACHE.update(epoch=ep, single=out[0], screen=out[1], rules=out[2])
    return out
_SKILL_INJECT_MIN = 2   # 注入阈值（总分）

# 超大技能渐进式加载：正文 > 此预算时，注入改为
# 「目录 + 首段正文 + read_skill 按需读指针」——方法论尾部章节（执行流程/注意事项）
# 不再被 body[:3000] 硬切丢失；同会话已注入过的技能只发一行指针，不再重复注入。
_SKILL_BODY_CAP = 2200

# 会话级技能去重表的容量上限（D-12）
# 【为什么必须有上限】`_skill_seen` 是 {session_id: {已注入技能名}}，原实现只增
# 不减 ⇒ 服务不重启就一直涨（长跑内存增长点，设计文档 D-12）。
# 【为什么是 LRU 不是 FIFO】这张表的唯一作用是「同会话不重复灌正文」（降 token）。
# 若按 FIFO 淘汰，一个长期活跃的老会话会被先踢 ⇒ 它下一轮重新灌一次正文，
# 恰恰是这张表要避免的事。所以按**访问**刷新热度。
# 【为什么淘汰是安全的】它只影响「正文 vs 一行指针」：淘汰 ⇒ 下次重注一次正文，
# 正确性不变，只多花一次 token ⇒ fail-open 方向天然安全。
# 【为什么走 env】工程红线：阈值不硬编码。脏值回落默认且夹紧到 >=1 ——
# 容量 0 会让「刚插入就被自己挤掉」，去重表蜕化成永空集，静默放大 token 看不出报错。
_SKILL_SEEN_MAX_DEFAULT = 512


def _skill_seen_max() -> int:
    """`_skill_seen` 的会话容量上限（QD_SKILL_SEEN_MAX，默认 512）。

    约定：解析失败 / 非正值一律夹紧到 >=1（或回落默认），**不抛**——
    这张表挂了最坏也只是多注一次正文，不该让整轮对话失败。
    """
    raw = os.getenv("QD_SKILL_SEEN_MAX")
    if raw is None or not str(raw).strip():
        return _SKILL_SEEN_MAX_DEFAULT
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        logger.debug("[skill_seen] QD_SKILL_SEEN_MAX=%r 非整数，回落默认 %s",
                     raw, _SKILL_SEEN_MAX_DEFAULT)
        return _SKILL_SEEN_MAX_DEFAULT
    if v < 1:
        # 0/负数 ⇒ 去重表会变永空集（每轮重复灌正文），按 1 处理至少保住当前会话
        return 1
    return v


# 会话实例缓存容量上限（QD_SESSION_MAX，默认 256）：防长跑进程按会话数无界泄漏。
# 与 _SKILL_SEEN_MAX 同约定：解析失败/非正一律回落默认（不抛；缓存挂了最多多建一次实例）。
_SESSION_MAX_DEFAULT = 256


def _session_max() -> int:
    """`_sessions` 的会话容量上限（QD_SESSION_MAX，默认 256）。"""
    raw = os.getenv("QD_SESSION_MAX")
    if raw is None or not str(raw).strip():
        return _SESSION_MAX_DEFAULT
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return _SESSION_MAX_DEFAULT
    return v if v >= 1 else _SESSION_MAX_DEFAULT


_EXECUTABLE_SKILLS_CACHE: Optional[dict] = None


def _executable_skills() -> dict:
    """执行型技能白名单（单一真源：全自动发现）。

    2026-11-28：去掉手工维护的 skill_run.EXECUTABLE_SKILLS 合并，
    改为纯自动发现 `QDSkillAdapter._build_executable_skills_map()`。

    【加载方式】包内相对导入，避免 sys.path 查找与双实例隐患。
    fail-open：取不到返回 {}（退化为注正文，行为等同改前，不会更坏）。
    """
    global _EXECUTABLE_SKILLS_CACHE
    if _EXECUTABLE_SKILLS_CACHE is not None:
        return _EXECUTABLE_SKILLS_CACHE
    try:
        # 自动发现（零配置，目录即技能）
        from .skills_adapter import QDSkillAdapter
        adapter = QDSkillAdapter()
        auto_map = adapter._build_executable_skills_map()
        
        if auto_map:
            _EXECUTABLE_SKILLS_CACHE = auto_map
            logger.info(
                "[skill_block] 执行型白名单：自动发现完成 共 %d 个",
                len(auto_map)
            )
        else:
            _EXECUTABLE_SKILLS_CACHE = {}
            logger.warning("[skill_block] 执行型白名单为空（自动发现无技能）")
    except Exception as e:
        logger.debug("[skill_block] 执行型白名单加载失败（fail-open 退化为注正文）: %s", e)
        # 异常只是本轮 fail-open，不写成终身缓存；合法空表仍沿上方路径缓存。
        return {}
    return _EXECUTABLE_SKILLS_CACHE


def _canonical_skill_name(skills, name: str) -> str:
    """显示名 → 目录名。

    `list_skills()` 返回的是 frontmatter **显示名**，与 `EXECUTABLE_SKILLS` 的键
    （**目录名**）同口径。历史遗留里显示名（连字符）与目录名（下划线）不同口径，
    不归一化会让 `
    `_executable_skills().get(显示名)` 恒为 None ⇒ 执行型技能永远进不了
    分发卡片分支、退化成灌方法论正文（实测注 2529 字正文而非 407 字卡片）。
    复用 adapter 既有的 display→name 映射（`skills.get()`，与 `skill_tools.run_skill`
    同口径，见其 2026-10-12 注释），不另写字符串替换。取不到时原样返回（fail-open）。
    """
    try:
        info = skills.get(name)
        if info is not None and getattr(info, "name", ""):
            return info.name
    except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
        _warn_once("qd_service.py:634", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
    return name


# 分发卡片模板（外置）：卡片正文规则在 prompts/dispatch_card.md，
# 本文件只保留参数计算与 format 填充——改卡片措辞无需动代码。模板是模块
# import 时加载的常量（prompts/ 加载器约定），改 .md 后需重启进程生效。
# 【逐字保文】模板输出必须与  起的 f-string 版本逐字节一致：
# qd_smoke.test_38 对卡片有内容断言（run_skill 签名/入口/结果读法/空结果
# 纪律/非空纪律），改措辞前先 dump 基线做字节级比对（tmp/dispatch_card_verify.py）。
_DISPATCH_CARD_TPL = _load_prompt("dispatch_card")


def _with_fragment_patch(text: str, name: str, catalog=None) -> str:
    """片段呈现文本后附片段补丁（A1）。

    仅 `QD_FRAGMENT_PATCH=active` 且有命中时才有内容；默认 shadow 下返回原文，
    保证与旧行为逐字节一致（`qd_smoke.test_38` 的卡片断言不受影响）。
    任何异常 fail-open 返回原文 —— 补丁是增益层，不能影响片段注入。
    """
    try:
        from .fragment_patch import render
        hint = render(name, catalog)
    except Exception:
        hint = ""
    return f"{text}\n\n{hint}" if hint else text


def _dispatch_card(name: str, spec) -> str:
    """执行型技能 → 分发卡片（2026-10-10）：不注方法论正文，只注
    「何时派 / 怎么派 / 入口 / 结果怎么读」。

    【为什么执行型不注正文】正文是分步方法论，注进主上下文有两个害处：
    ① 正确姿势是 run_skill 一行派活、只回预览摘要，正文全量注入违背 B 的
    「上下文 O(摘要)」；② 模型照着分步方法论在主对话硬跑的概率上升——与
    system_template §重活分发**抢方向盘**。正文并未删除：read_skill 按需读
    兜底仍在，模型真要方法论仍拿得到。

    【外置·2026-10-16】卡片正文外置到 prompts/dispatch_card.md（占位符
    {name}/{fn_note}/{default_fn}；字面花括号写 {{ }}），本函数只算三个实参。
    `default_fn or "run"` 的落空逻辑保留在此处算完再传 str 进模板——模板里
    不放表达式，避免措辞之外的行为也散进 .md。
    """
    try:
        _mod_path, entries, default_fn = list(spec)[:3]
    except Exception:
        entries, default_fn = (), "run"
    entries = list(entries or ())
    fn_note = "、".join(entries) if entries else str(default_fn or "run")
    card = _DISPATCH_CARD_TPL.format(
        name=name, fn_note=fn_note, default_fn=str(default_fn or "run"))
    return _with_fragment_patch(card, name)


def _extract_declared_calls(body: str) -> dict:
    """从技能正文提取「声明的调用语句」→ {工具名: {参数名: 字面量}}（P1，2026-12-10）。

    【为什么】qd_system 行为红线要求技能调用语句逐字照抄（即兴改值是实测事故
    源：scope=stock 被改成别的），但此前只有 prompt 纪律、代码零强制。本函数
    把声明字面量解析成可对账的结构，供 execute_action 偏离检测消费。

    【口径】只收首次出现、参数值非空的 `工具名(参数="值", ...)` 形态（技能正文
    的用法示例）；数字开头的值按示例代码对待（随用户任务合法变化，不判），
    只判非数字字面量的枚举/关键字偏离（事故源正是这类）。
    """
    out: dict = {}
    if not body:
        return out
    for m in re.finditer(r'([a-z][a-z0-9_]*)\(\s*([a-z_]+)="([^"]*)"'
                         r'(?:\s*,\s*[a-z_]+=(?:"[^"]*"|\S+))*\)', body):
        tool = m.group(1)
        pairs: dict = {}
        inner = m.group(0)[len(tool) + 1:-1]  # 去掉「工具名(」前缀与「)」后缀
        for pm in re.finditer(r'([a-z_]+)="([^"]*)"', inner):
            k, v = pm.group(1), pm.group(2)
            if v[:1].isdigit():
                continue
            pairs[k] = v
        if tool not in out:
            out[tool] = pairs
    return out


def _skill_block(name: str, body: str, skills) -> str:
    """技能注入块：小技能全文；超大技能 = 使用场景（首个 ## 段）+ 小节清单 + 按需读路标。

    【2026-10-20 修正·用户裁定】超大技能**不再盲截正文**：
    旧实现 `_clip(body, _SKILL_BODY_CAP)` 把正文前 2200 字按句边界砍一段塞进
    上下文，常砍在"使用场景"段中部 ⇒ 模型拿到半句指令（比"明确告知已截断"更难
    识破）。改为给模型**决策所需的最小信息**：
      ① 使用场景 —— 首个 ## 段（技能里通常即"使用场景/何时用"引导段），告诉模型
         "该不该用、怎么用"；该段之前真有 H1 之外的实质前言也一并保留；
      ② 小节清单 —— 全部 ## 段标题，模型据此决定 read_skill(heading=...) 取哪节；
      ③ 按需读路标 —— read_skill(name) 全文 / read_skill(name, heading=) 单节 / 资源。
    read_skill(heading=...) 的小节选择机制（skills_adapter.load_section）早已存在，
    此前注入层没用它、一直盲截正文——本次改为由它收口。_clip 只作为**单段极端过长**
    的兜底（不截断整篇、不截断决策段）。
    """
    if len(body) <= _SKILL_BODY_CAP:
        return _with_fragment_patch(body, name, skills)
    sections = []
    try:
        sections = skills.load_sections(name) or []
    except Exception as _he:
        # 不能静默：拿不到段落时下文 outline 退化成"（无）"，与"该技能本来
        # 就没有小节"在输出上完全无法区分，事后排查必然被误导。
        logger.debug("[skill_block] %s 取段落失败（fail-open）: %s: %s",
                     name, type(_he).__name__, _he)
    # 真实正文段（排除 (前言) 占位与无结构的 (全文) 包）
    body_sections = [s for s in sections if s.heading not in ("(前言)", "(全文)")]
    # 真·前言：首个 ## 之前、剔除 H1 标题行后仍有实质内容才保留（罕见；避免把
    # "# 文档标题"这种与技能名重复的行塞进去）。
    preamble = ""
    for s in sections:
        if s.heading == "(前言)":
            _clean = re.sub(r"(?m)^#\s+.*$", "", s.content).strip()
            if _clean:
                preamble = _clean
            break
    if body_sections:
        # ① 使用场景：首个 ## 段（最贴近"该不该用/怎么用"的引导段）
        scenario = body_sections[0].content.strip()
        # 兜底长度保护：单段极端过长（个别技能把使用场景写成长文）才按句边界截断
        if len(scenario) > _SKILL_BODY_CAP:
            scenario = _clip(scenario, _SKILL_BODY_CAP)
        if preamble:
            scenario = preamble + "\n\n" + scenario
        # ② 小节清单：所有 ## 段标题
        headings = [s.heading for s in body_sections]
        outline = "；".join(str(h).strip("# ").strip() for h in headings[:20]) or "（无）"
    else:
        # 无 ## 结构（罕见）：取首段作为降级引导段，绝不盲截整篇
        scenario = _first_paragraph(body)
        headings = []
        outline = "（无）"
    # ③ 资源路标：只在技能**真的有**引用文件时才给（实测多数技能无资源，
    # 无条件给会诱导一次必然失败的工具调用，白花一轮）。
    _res_hint = ""
    try:
        if skills.list_resources(name):
            _res_hint = (f'；参考资料用 read_skill(name="{name}", '
                         f'resource="references/<文件>")')
    except Exception:
        _res_hint = ""
    return _with_fragment_patch(
        f"{scenario}\n\n"
        f"[技能大纲] 正文共 {len(body)} 字符，分 {len(headings)} 节：{outline}\n"
        f"[按需读取] 要完整正文用 read_skill(name=\"{name}\")；"
        f"只看某小节用 read_skill(name=\"{name}\", heading=\"<小节关键词>\"){_res_hint}。",
        name, skills)

# 领域闸门：范围/意图加分**只在域语境下生效**。
# 没有它会出现实测到的误伤：'写个跑马灯页面' 因"无标的 ⇒ 全市场筛选类 +2"
# 拿到 2 分，被注入 3000 字的选股技能正文 —— 正是本系统最怕的"文不对题"回归
# （此前跑马灯被记忆/行情带偏是同一类事故）。非域问题只保留词典分。
# 2026-12-14（约束 #2/#14 修复）：词表**硬编码正则移除**——改惰性读域卡片。
# 2026-12-19（域硬编码收敛）：框架不再点名 finance 卡片——闸门词表 = 所有在卡片
# `policy["skill_gate"]=True` 声明的域 `domain_keywords` 并集（单一域词真源，
# 与路由/归属同源）；注册表 epoch 变则重建（测试 register/restore 立即生效）。
_SKILL_GATE_RE = None
_SKILL_GATE_EPOCH = -1
# 无域声明闸门时的"永不命中"正则：闸门只用于**加分**，最坏退化为
# "无实体的问题只保留词典分"（不崩、不误注入），故不需要关键词兜底。
_SKILL_GATE_NEVER = re.compile(r"(?!x)x")


def _skill_gate_re() -> "re.Pattern[str]":
    """技能域闸门正则：声明 `skill_gate` 的卡片域关键词并集（惰性 + epoch 失效）。"""
    global _SKILL_GATE_RE, _SKILL_GATE_EPOCH
    try:
        from .domain_profiles import epoch, load_profile, registered_domains
        ep = epoch()
        if _SKILL_GATE_RE is not None and _SKILL_GATE_EPOCH == ep:
            return _SKILL_GATE_RE
        words: list = []
        for dom in registered_domains():
            try:
                prof = load_profile(dom)
            except Exception:
                continue
            if not (prof.policy or {}).get("skill_gate"):
                continue
            for w in (prof.domain_keywords or ()):
                if w and w not in words:
                    words.append(w)
        _SKILL_GATE_RE = (re.compile("|".join(re.escape(w) for w in words))
                          if words else _SKILL_GATE_NEVER)
        _SKILL_GATE_EPOCH = ep
        return _SKILL_GATE_RE
    except Exception:
        return _SKILL_GATE_NEVER


def _skill_score(desc_l: str, keys, msg_l: str, has_entity: bool) -> int:
    """技能匹配总分 = 词典分 + 范围信号 + 意图信号（全确定性，无 LLM）。"""
    base = sum(1 for k in keys if k in desc_l)
    # 非金融语境 ⇒ 不加分（防"跑马灯"类误注入，见上方闸门注释）
    if not has_entity and not _skill_gate_re().search(msg_l):
        return base
    _single, _screen, _rules = _skill_signals()
    bonus = 0
    if has_entity:
        if any(w in desc_l for w in _single):
            bonus += 2
    elif any(w in desc_l for w in _screen):
        bonus += 2
    for q_rx, d_rx, add in _rules:
        if q_rx.search(msg_l) and d_rx.search(desc_l):
            bonus += add
    return base + bonus


def _rank_skills(cands: list, keys, msg_l: str, has_entity: bool) -> list:
    """候选技能排序（纯确定性：词典分 + 范围/意图信号，无 LLM、无权重乘子）。

    2026-10-19 阶段 5（§14.3）：历史权重乘子摘除——排序不乘权重（纯确定性基线）。
    2026-12-28 P0-2：数据源 `qd_agent_weights.layer='skill'` 的 n=0 已在信号端修复
    （skill 行继承根判定），该层由 skill_brewer.maybe_revise 消费；版本级影子链
    qd_skill_feedback 已按方案 A 下线（读口零调用方），排序暂不消费版本级反馈。
    本函数是**预选不可用时的关键词回落路径**，保持纯确定性基线：排序稳定、
    可复现，也是反馈重排出问题时的对照基准。

    返回 [(分, name), ...] 按分降序、同名按 name；注入阈值
    （_SKILL_INJECT_MIN）消费本函数的原始分。
    """
    out = []
    for c in cands:
        if not isinstance(c, dict):
            continue
        hay = f"{c.get('name', '')} {c.get('description', '')}".lower()
        nm = c.get("name") or ""
        sc = _skill_score(hay, keys, msg_l, has_entity)
        if sc > 0:
            out.append((sc, nm))
    out.sort(key=lambda t: (-t[0], t[1]))
    return out


def _build_default_model():
    """从 .env 构建 mimoagent 模型（OpenAI 兼容 chat 协议）。

    【F5（2026-10-17）：收敛到 llm.py —— agent 链路唯一 LLM 出口】
    此前这里直调 `mimoagent.models.get_model(config={...})`，与 chain/、skill/
    evidence 全都经 `llm.get_model` 形成**第二条构造路径**：绕过 provider 解析、
    模型实例缓存，且不带超时（回落 mimo 默认 3600s，一次网络挂起吊死整条链）。
    现统一走 `llm.get_model` ⇒ 与其余调用点共用同一份「解析 + 缓存 + 超时」。

    保持不变的部分：`temperature` / `max_tokens` 仍经 `model_kwargs` 原样透传；
    base_url / api_key / model 仍只认 `OPENAI_*`（与改造前逐字同源，不随
    `LLM_PROVIDER` 漂移）。

    超时（用户裁定 A1，2026-10-17）：主链默认 **120s**（原 mimo 默认 3600s），
    `QD_LLM_TIMEOUT` 显式设置时覆盖 —— 与 chain/skill 同一旋钮、同一默认值档。

    流式（2026-10-20，用户裁定「不拦截 mimoagent、走生产 SDK」后的重做）：
    mimo `OpenAIChatModel._query` 第 2 行即
    `stream = bool(call_kwargs.pop("stream", False))`，`call_kwargs` 来自
    `self.config.model_kwargs | kwargs` ⇒ **在 model_kwargs 传 stream 即可让主循环
    流式化**，不覆盖 mimo 内部方法、不替换模型类，走的仍是 mimo 自己的
    `self.client`（openai SDK）。实测流式墙钟约省 1/3（网关流式生成更快；
    且 openai SDK 非流式 timeout 计整段生成，流式 timeout 按 chunk 间计，
    大上下文慢尾不再 120s 读超时+重发）。`QD_LLM_STREAM=0` 回落非流式。
    """
    import os
    from .llm import get_model
    try:
        timeout = float((os.getenv("QD_LLM_TIMEOUT") or "").strip() or 120)
    except ValueError:
        timeout = 120
    # 默认开流式：见 docstring。注意 stream 进 model_kwargs 会进缓存键（_freeze），
    # 开/关是两个 Model 实例——正确语义（协议不同不该复用连接）。
    stream = (os.getenv("QD_LLM_STREAM") or "1").strip() not in ("0", "false", "False")
    return get_model(
        base_url=os.getenv("OPENAI_BASE_URL") or None,
        api_key=os.getenv("OPENAI_API_KEY", ""),
        model=os.getenv("OPENAI_MODEL", "qwen-plus"),
        timeout=timeout,
        model_kwargs={
            "temperature": _safe_env_float("AGENT_LLM_TEMPERATURE", 0.1),
            "max_tokens": _safe_env_int("OPENAI_MAX_TOKENS", 16384),
            "stream": stream,
        },
    )


class QDAgentService:
    """会话化 QDAgent 服务。"""

    def __init__(
        self,
        *,
        model: Any = None,
        memory: Any = None,
        retriever: Any = None,
        skills: Any = None,
        agent_config: Optional[dict] = None,
    ):
        # 每步 LLM 输入/输出默认落盘（tmp/llm_capture/；QD_LLM_CAPTURE=0 关闭）
        try:
            from .llm_capture import maybe_install as _llm_cap_install
            _llm_cap_install()
        except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
            _warn_once("qd_service.py:936", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
        self._model = model            # None → 首次 chat 时按 .env 构建
        self.memory = memory
        self.retriever = retriever
        self.skills = skills
        self.agent_config = dict(agent_config or {})
        # cwd 钉死 backend_api_python（根因修复）：runner 批执行入口
        # `python -m app.agent.tools._runner` 依赖 cwd=backend_api_python（app 包
        # 在此目录下）。CLI 从项目根启动时 env cwd=启动目录 ⇒ ModuleNotFoundError，
        # 模型对同一失败命令确定性重试（67 步螺旋病灶之一，实测 Error while find…）。
        # 钉死后 tmp/batch.json 落盘路径与 runner 的 DEFAULT_OUT_DIR 口径一致。
        from .paths import backend_root
        self._env = get_environment({"environment_class": "local",
                                     "cwd": str(backend_root())})
        # 会话实例缓存：带容量上限的 LRU（防长跑进程按会话数无界增长泄漏）。
        # 与 _skill_seen 同款设计（D-12 先例）：OrderedDict 键序即热度（尾=最近），
        # 唯一入口 _get_agent 里 move_to_end + 超容量淘汰；**活跃会话（锁被占用）不逐**。
        # env QD_SESSION_MAX（默认 256）；淘汰即清实例+锁+去重集合，下次同会话重建（正确性不变）。
        self._sessions: "OrderedDict[str, Any]" = OrderedDict()
        # 会话级技能注入去重（降 token）：同会话已注入过的技能
        # 只发一行指针，不再每轮重复灌正文（5 轮 × 3000 字的重复实测存在）
        # D-12：改为**带容量上限的 LRU**。OrderedDict 的键顺序即热度
        # （尾=最近访问）；写入与淘汰一律经 `_skill_seen_for()`，不要在这里直接
        # setdefault —— 那会绕过上限，把 D-12 改回没做（原 AST 守卫
        # test_v6_skill_seen_lru 已于 2026-12-28 随技能守卫清理一并移除）。
        self._skill_seen: "OrderedDict[str, set]" = OrderedDict()
        self._lock = threading.Lock()
        # A-01（更正）：per-session 串行化锁，用 **threading.Lock** 且
        # 串行化点下沉到 `_run_sync`（to_thread 的 T2 工作线程）内。
        # asyncio.Lock 不放在 `chat`（协程层）：超时取消（`wait_for` 抛
        # CancelledError）会让 `async with` 释放锁，孤儿 run 的 T2 线程逃逸出串行化，
        # 与后续同会话 run 并发交错改同一 QDAgent 实例 —— 锁形同虚设。
        # threading.Lock 在 T2 内 acquire/release，不受 asyncio 取消影响，覆盖所有路径
        # （正常 / 超时孤儿 / 后续重入）；不同会话拿不同锁 ⇒ 并行不误伤吞吐。
        # 字典本身由 `self._lock` 保护（瞬态加锁，不跨 await 持有）。
        self._session_locks: dict[str, threading.Lock] = {}
        # P1-2（2026-12-28）：会话在途计数（refcount）。`_session_lock()` 返回锁对象到
        # `acquire()` 之间锁尚未 locked，`_evict_sessions_locked` 单看 locked() 会误判
        # "空闲"而淘汰 ⇒ 本次 run 拿着已移出字典的锁，与新实例并发（同会话两实例）。
        # 故在 acquire **之前**登记，释放后递减；淘汰/去重表 LRU 一律按它判活跃。
        self._session_inflight: dict[str, int] = {}

    # 会话级串行化锁（A-01）
    def _session_lock(self, session_id: str) -> threading.Lock:
        """取（并惰性创建）某会话的串行化锁 —— 本类**唯一**入口。

        返回 **threading.Lock**（不是 asyncio.Lock）：串行化点在 `_run_sync`（T2 工作
        线程）内 acquire/release，不受 asyncio 取消影响，覆盖超时孤儿 run。共享的
        `QDAgent` 实例不会被同会话的两个线程并发 `run()` 交错改写；`bind_run_session`
        的会话钩子表也不会被同一会话的并发 run 互相抹。不同会话拿不同锁 ⇒ 并行不误伤。
        """
        key = str(session_id)
        with self._lock:                      # threading.Lock 只保护字典增删（瞬态）
            lk = self._session_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._session_locks[key] = lk
            return lk

    # 会话在途计数（P1-2）
    def _session_active_locked(self, key: str) -> bool:
        """该会话是否活跃（调用方须已持 `self._lock`）。

        活跃判据 = 有在途 run（refcount>0）**或** 串行化锁被占用。前者覆盖
        `_session_lock()→acquire()` 之间的窗口，后者覆盖孤儿 run 仍持锁的时段。
        """
        if self._session_inflight.get(key, 0) > 0:
            return True
        lk = self._session_locks.get(key)
        return bool(lk is not None and lk.locked())

    def _session_inflight_dec(self, key: str) -> None:
        with self._lock:
            n = self._session_inflight.get(key, 0) - 1
            if n > 0:
                self._session_inflight[key] = n
            else:
                self._session_inflight.pop(key, None)

    def _acquire_session_lock(self, session_id: str,
                              run_id: str = "") -> Optional[threading.Lock]:
        """登记在途 + 获取会话串行化锁（本类唯一入口，替代裸 `lk.acquire()`）。

        返回锁对象；未拿到返回 None（此时**不**保留在途登记）。两种放弃原因：
          · `QD_SESSION_LOCK_TIMEOUT` 用尽（上一个 run 卡死）；
          · 本 run 的停止位被置（调用方墙钟超时 / 用户停止）。

        【P0-1 残余（2026-12-28）：为什么切片轮询而不是一次性 acquire】旧实现
        `lk.acquire(timeout=600)` 是**不可打断**的阻塞：调用方（`run_agent` 默认
        300s、MQ 任务 timeout）早已 `join` 超时返回并置了本 run 停止位，等待线程
        却还要傻等满 600s。MQ 只有 4 个 worker ⇒ 几个弃等线程就能把队列饿死
        （任务排队无人消费）。改为按 `_LOCK_POLL_S` 切片轮询，每片检查停止位：
        放弃方一置位，这里 ≈1 片内退出，复用既有停止位通道（不新增 deadline 参数，
        同时覆盖墙钟超时与用户停止两种来源）。
        """
        import time as _time        # 仅本方法用（切片轮询计时）；模块级不引入以减噪音
        key = str(session_id)
        lk = self._session_lock(key)
        with self._lock:
            self._session_inflight[key] = self._session_inflight.get(key, 0) + 1
        try:
            _lock_to = _safe_env_float("QD_SESSION_LOCK_TIMEOUT", 600)
        except Exception:
            _lock_to = 600.0
        _poll = 0.5                     # 单片等待上限（停止位检查粒度）
        _deadline = (_time.monotonic() + _lock_to) if _lock_to > 0 else None

        def _abandoned() -> bool:
            """本 run 是否已被放弃（停止位置位）。无 run_id ⇒ 无从判断，恒 False。"""
            if not run_id:
                return False
            try:
                from .qd_hooks import is_stop_requested_run
                return is_stop_requested_run(str(run_id))
            except Exception:
                return False            # 停止位通道不可用 ⇒ 退回纯超时语义（fail-open）

        try:
            while True:
                if _abandoned():
                    self._session_inflight_dec(key)
                    logger.info("[session] 等待会话锁期间本 run 已被放弃（超时/停止），"
                                "不再排队：%s run=%s", key, run_id)
                    return None
                if _deadline is None:
                    _slice = _poll
                else:
                    _left = _deadline - _time.monotonic()
                    if _left <= 0:
                        self._session_inflight_dec(key)
                        logger.warning("[session] 会话锁等待超时 %ss，拒绝本轮：%s",
                                       _lock_to, key)
                        return None
                    _slice = min(_poll, _left)
                if lk.acquire(timeout=_slice):
                    return lk
        except BaseException:
            self._session_inflight_dec(key)
            raise

    def _release_session_lock(self, session_id: str, lk: threading.Lock) -> None:
        """释放串行化锁并递减在途登记（与 `_acquire_session_lock` 成对使用）。"""
        try:
            lk.release()
        finally:
            self._session_inflight_dec(str(session_id))

    # 会话
    def _get_agent(self, session_id: str) -> Any:
        key = str(session_id)
        with self._lock:
            agent = self._sessions.get(key)
            if agent is None:
                if self._model is None:
                    self._model = _build_default_model()
                from .qd_sdk.agent import build_sdk_agent
                agent = build_sdk_agent(self._model, self._env, **self.agent_config)
                self._sessions[key] = agent
            # LRU：访问即刷新到队尾；超容量淘汰最久未访问的**非活跃**会话
            self._sessions.move_to_end(key)
            self._evict_sessions_locked()
            return agent

    def _evict_sessions_locked(self) -> None:
        """按容量上限淘汰 `_sessions`（调用方须已持 `self._lock`）。

        LRU：从队首（最久未访问）淘汰；**跳过活跃会话**——其 per-session 锁被占用说明
        正有 run 在用该实例，淘汰会造成同会话两实例并发。淘汰同步清 `_session_locks` /
        `_skill_seen`，下次同会话重建（正确性不变，仅丢对话实例态）。
        """
        cap = _session_max()
        if len(self._sessions) <= cap:
            return
        for k in list(self._sessions.keys()):
            if len(self._sessions) <= cap:
                break
            if self._session_active_locked(k):
                continue                      # 活跃会话不逐（P1-2：含 acquire 前的在途窗口）
            self._sessions.pop(k, None)
            self._session_locks.pop(k, None)
            self._skill_seen.pop(k, None)

    def _skill_seen_for(self, session_id: Any) -> set:
        """取（并刷新）某会话的技能去重集合——`_skill_seen` 的**唯一**入口。

        · 键归一化为 `str(session_id)`：与 `_get_agent` 同口径（设计 §易错点），
          否则将来加清理逻辑时会漏删。
        · 访问即 `move_to_end`：实现 LRU（不是 FIFO）。
        · 超容量淘汰最久未访问的会话。被淘汰者下次拿到**空集** ⇒ 重注一次正文，
          正确性不变（fail-open）。
        """
        key = str(session_id)
        with self._lock:
            seen = self._skill_seen.get(key)
            if seen is None:
                seen = set()
                self._skill_seen[key] = seen
            self._skill_seen.move_to_end(key)
            cap = _skill_seen_max()
            while len(self._skill_seen) > cap:
                victim = next((k for k in self._skill_seen
                               if k != key and not self._session_active_locked(k)), None)
                if victim is None:
                    break       # P1-2：全是活跃会话 ⇒ 宁可暂时超上限，也不驱逐在跑的
                self._skill_seen.pop(victim, None)   # 队首即最久未访问（OrderedDict 序）
            return seen

    # 自动预取（功能对账：RAG/记忆注入体验等价）
    def _prefetch(self, message: str, session_id: str,
                  resolve_info: Optional[dict] = None) -> tuple[str, dict]:
        """拼装上下文并返回 (注入后任务文本, 留痕报告)。

        留痕报告（2026-10-01）记录每个候选块：注入/丢弃 + 字符数 + 原因，
        由 QDAgent.trace_prefetch 落 trace —— "为什么它会这么说"不再靠猜。

        resolve_info（2026-10-01 新增）：`resolvers/bridge.resolve()` 的产出。
        用于 ①注入已识别标的/领域 ②给技能选择提供"有没有标的"这个范围信号
        ③F2 返工（2026-10-17）：其 effective_input 含相对日就地标注（如「后天(2026-10-19)」），
        作为**模型看到的用户问题**下发，禁止模型自行口算相对日 ⇒ 消除日期幻觉。

        ★ 2026-12-28（P1-1 恒空契约清理）：`skill_hint`/`forge_refs` 两个入参已删——
        它们只由预选报告喂（`skill`/`reference_skills` 恒空）⇒ 永为空值。
        技能选择恢复为**单一来源**：BM25/关键词相关性（+ 显式点名），见下方 skill 块。
        """
        import time as _time
        _t0 = _time.perf_counter()
        parts: list[str] = []
        blocks: list[dict] = []
        # LLM 输入前端经验捕获（1118）：与 parts 同步记「实际注入块」的
        # 来源身份与正文，供 trace_prefetch 之后登记 candidate 经验。
        # 只记 injected 的块，正文在落 report 前脱敏+截断（见尾部推导）。
        capture_items: list[dict] = []
        # 执行型技能注入时卡片点名的工具（解耦修复）：卡片让模型用
        # `run_skill` 派活，但 `run_skill` 是**按需工具**（QD_ON_DEMAND_TOOLS 默认
        # 含它），而预选看的是剥掉注入后的**用户原始问题**、看不到技能
        # ⇒ 预选不会点它 ⇒ 模型要白花一轮 `search_resources` 才发现（实测 trace step1）。
        # 这里收集卡片点名的工具，经 report 传给 agent 在预选后就地激活。
        force_tools: list[str] = []
        # 实体解析结果：标的/领域/时间口径进上下文。
        # 澄清（clarify）不在这里处理——它在 _run_sync 里**短路反问**，不进执行。
        # ★ 2026-12-26：原 [PLANNER_ONLY] resolve 块随外部规划器退役一并无消费者，
        #   已删除；实体/时间口径改由 effective_input（下方 _user_q）承载。
        # P0-4（2026-12-28）：解析降级要**可见**（fail-open ≠ 静默）——本轮标的/时间
        # 口径没核对上时落一条 trace 诊断项（injected=False，不进提示词、不改交付），
        # 事后可从 trace_prefetch 对账"这轮结论的标的是不是没核过"。
        if (resolve_info or {}).get("degraded"):
            blocks.append({
                "kind": "resolver_degraded", "injected": False, "chars": 0,
                "reason": "实体解析降级（域：%s）" % (
                    "、".join(str(d) for d in (resolve_info.get("degraded_domains") or []))
                    or "整轮")})
        _dom = str((resolve_info or {}).get("domain") or "").strip().lower()
        if not _dom:
            try:
                from .chain.claims import classify_domain as _cd
                _dom = str(_cd(message) or "").strip().lower()
            except Exception:
                _dom = ""
        # 域注入块（market_rules/prob_contract/p_up + 复用的 discipline）：
        # 所属域与块表由组合根给出（A1/A2 消 `if _dom == "finance"`，域缺席 = 全跳过）；
        # 四块都是模块函数（单入单出 + block_dict + fail-open），这里只做
        # "取绑定 + 调用 + append + 记录"的薄编排，可独立重试/单测。
        _dom, _blocks = _domain_blocks(_dom, resolve_info)
        _market_rules_block = _blocks.get("market_rules")
        _discipline_block = _blocks.get("discipline")
        _prob_contract_block = _blocks.get("prob_contract")
        _pup_inject_block = _blocks.get("pup_inject")
        _analysis_method_block = _blocks.get("analysis_method")
        if _blocks:
            if _market_rules_block:
                _mr = _market_rules_block(_dom)
                if _mr:
                    parts.append(_mr)
                    blocks.append({"kind": "market_rules", "injected": True, "chars": len(_mr),
                                   "_probe": _mr,
                                   "reason": "域注入块 market_rules"})
            # 域纪律（2026-12-26 恢复：外部规划器退役后它曾随 [PLANNER_ONLY] 一起被剥离，
            # 实际从未进过主 agent；现文档已瘦身到判断/输出口径，故直接常驻主任务）。
            if _discipline_block:
                _dc = _discipline_block(_dom)
                if _dc:
                    parts.append(_dc)
                    blocks.append({"kind": "discipline", "injected": True, "chars": len(_dc),
                                   "_probe": _dc,
                                   "reason": "域纪律(取证契约/数值口径/输出格式)"})
            # 分析方法（T1 提智·2027-01-01）：finance 域正面推理脚手架，仅 finance 注入；
            # 与纪律（禁令）互补。域专属内容只在拔插点，不进全局 system prompt（约束 2/15）。
            if _analysis_method_block:
                _am = _analysis_method_block(_dom)
                if _am:
                    parts.append(_am)
                    blocks.append({"kind": "analysis_method", "injected": True,
                                   "chars": len(_am), "_probe": _am,
                                   "reason": "域分析方法(假设驱动/多空对照/基率/口径先行)"})
            if _prob_contract_block:
                _pc, _pc_blk = _prob_contract_block()
                if _pc:
                    parts.append(_pc)
                    if isinstance(_pc_blk, dict):
                        _pc_blk["_probe"] = _pc
                    blocks.append(_pc_blk)
            if _pup_inject_block:
                _ec = str((resolve_info or {}).get("entity_code") or "").strip()
                # P1-6②（2026-12-15 多标的循环）：query 多标的（比较/多码）→ 逐标的注入
                # （resolve 单 entity 字段不够——按码循环；单标的零回归）。
                # 2026-12-19 收敛：代码判据读域卡片 `subject.code_pattern`（框架零 A 股正则）。
                _ec_codes = _entity_codes(message, _dom)
                if not _ec_codes:
                    _ec_codes = [_ec] if _ec else []
                _pbs = []
                for _c in dict.fromkeys(_ec_codes):
                    _pbs.append(_pup_inject_block(_c))
                _pb = "\n".join(x for x in _pbs if x)
                if _pb:
                    parts.append(_pb)
                    blocks.append({"kind": "p_up_ref", "injected": True, "chars": len(_pb),
                                   "_probe": _pb,
                                   "reason": "冻结基线当日T+1标定概率(%s)" % _ec})
        # 时间/实体增强后的用户问题（F2 返工）：解析器（TimeResolver 等）把
        # 相对日词**就地标注**进 effective_input（如「后天()」）。必须把它作为
        # 模型看到的用户问题下发——否则模型只拿原始问句自算相对日 ⇒ 幻觉（run10 H1）。
        # 原始 message 仅作各种匹配（技能/记忆相关度）与回落，避免被增强文本污染。
        _user_q = str((resolve_info or {}).get("effective_input") or "").strip() or message
        # ★ 2026-12-26：原 [PLANNER_ONLY] memory 块随外部规划器退役删除——
        #   记忆/案例已由 fewshot / memory_loop 卡片在主 agent 侧 pre_plan 注入，
        #   旧块构造后被 _run_sync 剥离、任何 LLM 都读不到（纯检索浪费）。
        # skill block(提智点 A + skill 进预选)——保留内联,二期再拆:
        #    原因:本块带 self._skill_seen_for 的 LRU 副作用 + 三出文本/force_tools/
        #    skill_resolved,拆分要改返回契约且 LRU 缓存语义不能被破坏;当前保留但
        #    内联区域已与其它三块隔离,主流程可读。
        _skill_resolved = ""
        _skill_candidates: list = []   # P1-1：技能漏斗候选快照（零 LLM，见 report）
        if self.skills is not None:
            try:
                cands = self.skills.list_skills() or []
                msg_l = message.lower()
                has_entity = bool((resolve_info or {}).get("entity_code"))
                # BM25 技能检索（替换词典计数内核）
                # 语义对齐 MiMo-Code：精确名/别名高置信 + BM25 相关性 + 三段置信
                # （auto 自动加载 / rank 排序给 agent 评估 / drop 弃）。
                # 金融闸门保留在本层：BM25 相关 ≠ 任务属于金融域——"跑马灯"
                # 误注入事故靠它拦截（域闸门注释），adapter 不掺和域判断。
                ranked_pairs: list = []
                tier_of_best = ""
                _engine_used = False
                if hasattr(self.skills, "match_skills"):
                    try:
                        _bm25 = self.skills.match_skills(message, top_k=3) or []
                        _engine_used = True
                    except Exception:
                        _bm25 = []
                else:
                    _bm25 = []
                if _bm25:
                    for m in _bm25:
                        _tier = str(m.get("tier") or "")
                        _sc = float(m.get("score") or 0.0) * 100  # 放缩到旧量纲附近
                        if m.get("matched_by") in ("exact", "alias"):
                            _tier = "auto"
                        ranked_pairs.append((_sc, str(m.get("name") or "")))
                        if not tier_of_best:
                            tier_of_best = _tier
                elif cands and not _engine_used:
                    # 回落路径：仅在 adapter 无 match_skills（旧 mock/桩实现）时
                    # 走原词典判定。引擎正常返回空（全 drop）**不回落**——drop 就是
                    # 判定，回落会推翻引擎语义。
                    keys = {k.lower() for k in message.split() if len(k) >= 2}
                    keys |= {msg_l[i:i + 2] for i in range(max(0, len(msg_l) - 1))}
                    ranked_pairs = _rank_skills(cands, keys, msg_l, has_entity)
                _bm25_used = bool(_engine_used and _bm25)
                best = ranked_pairs[0][1] if ranked_pairs else None
                best_score = ranked_pairs[0][0] if ranked_pairs else 0
                hit = False
                # 注入判据：BM25 高置信（tier=auto 且过量纲阈值）/
                # 回落路径旧阈值（词典分 ≥2）。中置信（tier=rank）不自动注入，
                # 记 blocks 留痕由报告层观察。
                # 域闸门（旧跑马灯抗性， 同步到 BM25 通道）：BM25
                # 相关 ≠ 任务属于域——非域语境（无标的且不匹配域闸门）
                # 只 rank 不 auto，与旧体系"非域问题只保留词典分"同语义。
                _domain_ctx = has_entity or bool(_skill_gate_re().search(msg_l))
                # ★ 不再用"域闸门"二次过滤 BM25 auto（2026-12-22 实测）：
                #   「明天买什么股?」BM25 tier=auto / score 45（阈值 2）却被
                #   `_domain_ctx=False` 拦下（无 6 位代码 + 闸门正则不匹配）⇒ 技能
                #   永不注入 ⇒ 模型只能逐工具硬跑（status=step_wrapped）。而闸门
                #   正则本身是**写在主框架里的金融域知识**，违反"主框架不带领域"；
                #   技能相关性应由技能自己的描述（BM25/alias）判定。
                _bm25_auto = (tier_of_best == "auto" and best_score >= _SKILL_INJECT_MIN)
                # P1-1（2026-12-28 恒空契约清理）：原「plan 是总规划器，没点名 = 不可用」
                # 的 G 门已删——它读的 `report["skill"]` 随预选退役恒空 ⇒ 门恒关 ⇒
                # BM25 auto 段的技能正文**永不注入**（只剩"显式点名 + 可发现目录"），
                # 与"关键词自然命中"的设计目标相反。现恢复单一来源：相关性达标即注入。
                _primary_ok = bool(best) and (
                    _bm25_auto or (not _engine_used and best_score >= _SKILL_INJECT_MIN))
                if not _primary_ok:
                    # 未注入时的判据快照（观测用）：没有这行就无法区分"没匹配到"
                    # 与"匹配到了被某道门拦下"，历史排查全靠猜（2026-12-22）。
                    logger.info("[prefetch] 技能未注入：best=%s tier=%s score=%.1f "
                                "bm25_used=%s bm25_auto=%s gate=%s",
                                best or "-", tier_of_best or "-", float(best_score or 0),
                                _bm25_used, _bm25_auto, _domain_ctx)
                seen = self._skill_seen_for(session_id)

                # 多技能候选编排（MiMo-Code skill-multi-injection
                #    语义）。三路汇成单一候选列表（保序去重，优先级 = 意图强度）：
                #    ① 高置信主技能（BM25 auto 段）
                #    ② **显式点名扫描**：消息文本中出现技能目录里的完整技能名
                #       （词边界整词匹配）。用户点名 = 明确意图，**绕过金融闸门**
                #       （BM25 相关才需要闸门，点名不需要——"用某技能分析我的
                #       持仓"不因任何语境而不给技能）。
                #    ③ BM25 其余 auto 段候选（金融闸门内，语义信号弱于点名）。
                #    MAX_AUTOLOAD（默认 3，env QD_SKILL_MAX_AUTOLOAD）预算封顶，
                #    溢出技能并入 [技能目录]（不注正文）。≥2 个实际注入 ⇒ 追加
                #    多技能编排提醒（MiMo-Code: orchestration reminder）。
                _MENTION_BOUND = r"(?<![a-z0-9_-])%s(?![a-z0-9_-])"
                _inject_list: list = []
                if _primary_ok and best:
                    _inject_list.append(best)
                for c in cands:
                    if not isinstance(c, dict):
                        continue
                    _cn = str(c.get("name") or "")
                    if (not _cn or _cn in _inject_list
                            or not c.get("available", True)):
                        continue
                    try:
                        if re.search(_MENTION_BOUND % re.escape(_cn), msg_l):
                            _inject_list.append(_cn)
                    except re.error:
                        continue
                # 边③：BM25 其余 auto 段候选（域闸门内）。原 `not _g` 前置条件随 G 门
                # 一起删除（P1-1 2026-12-28），否则 `_g` 未定义触发 fail-open。
                if _bm25_used and _domain_ctx:
                    for m in _bm25:
                        _mn = str(m.get("name") or "")
                        if (not _mn or _mn in _inject_list
                                or str(m.get("tier") or "") != "auto"
                                or (m.get("matched_by") not in ("exact", "alias")
                                    and float(m.get("score") or 0) * 100 < _SKILL_INJECT_MIN)):
                            continue
                        _inject_list.append(_mn)
                try:
                    _max_autoload = max(1, _safe_env_int("QD_SKILL_MAX_AUTOLOAD", 3))
                except (TypeError, ValueError):
                    _max_autoload = 3
                # 溢出技能不再单独记名单：现在由下方 [技能目录]（L1 常驻）统一列出
                # （未注入的全部技能都进目录，含溢出的那些）。
                _inject_list = _inject_list[:_max_autoload]

                _injected_names: list = []
                _skill_chars = 0
                _skill_probe = ""   # W-26：本块注入正文的代表串（首段实际入盘的文本），供尾部真值断言
                for _skill_name in _inject_list:
                    _best_canon = _canonical_skill_name(self.skills, _skill_name)
                    if _skill_name in seen:
                        _exec_spec = _executable_skills().get(_best_canon)
                        if _exec_spec is not None:
                            force_tools.append(_SKILL_DISPATCH_TOOL)
                        _ptr_tail = ("（执行型技能：重活直接派 run_skill，别读正文硬跑）"
                                     if _exec_spec is not None else "")
                        _route = ("" if _exec_spec is not None else
                                  "（按序执行：技能已给出⇒**先走技能流程**；"
                                  "取数工具见 [工具目录]（域工具用 code_call 的 tools.<name>），无需再检索工具名）")
                        _ptr = (
                            f"[技能指针：{_skill_name}] 正文本会话已注入过；"
                            f"要完整正文用 read_skill(name=\"{_skill_name}\"),"
                            f"只看某小节用 read_skill(name=\"{_skill_name}\", heading=\"…\")。{_ptr_tail}{_route}")
                        parts.append(_ptr)
                        _skill_chars += len(_ptr)
                        _skill_probe = _skill_probe or _ptr
                        capture_items.append({"kind": "skill", "text": _ptr,
                                              "chars": len(_ptr),
                                              "source_ref": f"skill:{_skill_name}:pointer"})
                        _injected_names.append(_skill_name)
                        hit = True
                        continue
                    _spec_exec = _executable_skills().get(_best_canon)
                    if _spec_exec is not None:
                        blk = _dispatch_card(_skill_name, _spec_exec)
                        parts.append(f"[技能分发卡片：{_skill_name}]\n{blk}")
                        _skill_chars += len(blk) + len(_skill_name) + 10
                        _skill_probe = _skill_probe or f"[技能分发卡片：{_skill_name}]\n{blk}"
                        capture_items.append({"kind": "skill", "text": blk,
                                              "chars": len(blk),
                                              "source_ref": f"skill:{_skill_name}:dispatch"})
                        force_tools.append(_SKILL_DISPATCH_TOOL)
                        seen.add(_skill_name)
                        _injected_names.append(_skill_name)
                        hit = True
                        continue
                    body = self.skills.load_body(_skill_name) or ""
                    if not body:
                        continue  # 空正文不算注入（不占 seen 也不标 hit）
                    blk = _skill_block(_skill_name, body, self.skills)
                    # P1（2026-12-10）：声明的调用语句挂到 agent，供 execute_action
                    # 偏离检测对账（解析失败 fail-open，不影响注入主链）。
                    try:
                        _dc = _extract_declared_calls(body)
                        if _dc:
                            _ag = self._get_agent(session_id)
                            if _ag is not None:
                                _existing = getattr(_ag, "_qd_declared_calls", None) or {}
                                _ag._qd_declared_calls = {**_existing, **_dc}
                    except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                        _warn_once("qd_service.py:1429", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
                    parts.append(
                        f"[相关技能：{_skill_name}]\n{blk}\n"
                        f"（按序执行：技能已给出⇒**先走技能流程**；"
                        f"取数工具见 [工具目录]（域工具用 code_call 的 tools.<name>），无需再检索工具名）")
                    _skill_chars += len(blk) + len(_skill_name) + 30
                    _skill_probe = _skill_probe or f"[相关技能：{_skill_name}]\n{blk}"
                    capture_items.append({"kind": "skill", "text": blk,
                                          "chars": len(blk),
                                          "source_ref": f"skill:{_skill_name}:body"})
                    seen.add(_skill_name)
                    _injected_names.append(_skill_name)
                    hit = True

                # 多技能编排提醒（MiMo-Code: mentioned.length >= 2 时注入
                #    orchestration reminder）：≥2 个技能实际注入时，给一段
                #    分工/顺序/收口约束——两技能做同一件事（重复派活的技能版）
                #    和"都注入了但哪个都没走"是真实失败形态。
                if len(_injected_names) >= 2:
                    _orch = (
                        "[多技能编排] 本轮命中 " + str(len(_injected_names)) + " 个技能："
                        + "、".join(_injected_names) + "。先用一句话判断各技能分工与"
                        "先后依赖（谁先谁后、谁的输出是谁的输入），没有依赖就只走最"
                        "相关的一个；禁止用两个技能做同一件事；输出按用户原问题收口。")
                    parts.append(_orch)
                    _skill_chars += len(_orch)
                    capture_items.append({"kind": "skill_orchestration", "text": _orch,
                                          "chars": len(_orch),
                                          "source_ref": "skill:orchestration"})

                # [技能目录]（L1 常驻，2026-12-24 用户裁定「技能好像无法加载」+「学
                #   Claude」）：**无条件**给出所有未注入技能的名字 + 一句话适用场景。
                # 【根因】此前技能可见性 = BM25 命中 ∧ 金融闸门 ∧ 非 G 模式，三者任一
                #   不成立模型就看不到任何技能名——实测「帮我看看贵州茅台明天走势」BM25
                #   全 drop（最该用的 auto-agent 一个字都没露出）、「写个跑马灯」同理 ⇒
                #   技能事实上"无法加载"（模型不知道存在，就不可能 read_skill）。
                # 【口径】对齐 Claude Code 渐进披露：L1 目录（名 + 描述，约 60 字/技能）
                #   常驻本轮 task；L2 正文仍按需 read_skill。只给能力清单，**不给推理
                #   脚手架**（cards/README.md T1 教训：无条件推理段会让 token 暴涨）。
                # 【排序】BM25 已排序的候选在前（相关性信号），其余按目录序补齐。
                _dir_names: list = []
                for _m in (_bm25 or []):
                    _n = str(_m.get("name") or "").strip()
                    if _n and _n not in _dir_names:
                        _dir_names.append(_n)
                _desc_of = {str(c.get("name") or ""): str(c.get("description") or "")
                            for c in (cands or []) if isinstance(c, dict)}
                for _c in (cands or []):
                    if not isinstance(_c, dict):
                        continue
                    _n = str(_c.get("name") or "").strip()
                    if _n and _n not in _dir_names and _c.get("available", True):
                        _dir_names.append(_n)
                _rank_names = [n for n in _dir_names
                               if n not in seen and n not in _injected_names
                               and n not in _inject_list][:8]
                _rank_hint = ""
                if _rank_names:
                    _labelled = []
                    for _n in _rank_names:
                        _d = (_desc_of.get(_n) or "").strip()
                        _labelled.append(f"- {_n}：{_d[:60]}" if _d else f"- {_n}")
                    _rank_hint = (
                        "[技能目录] 本轮未注入正文的技能（按需 `read_skill(name=…)` 取"
                        "正文，`read_skill(name, heading=…)` 取单节）：\n"
                        + "\n".join(_labelled)
                        + "\n判定本题**正是**某技能声明的适用场景时，应先 read_skill 取正文"
                          "再作答，并按其规定的口径与输出结构交付，不要用其它工具自行"
                          "拼装替代（那会绕过技能内规定的判断与准入规则）；"
                          "不适用则忽略本目录，不要为了用技能而改题。"
                          "本目录未列出的技能名一律不存在——不要凭记忆调用 "
                          "read_skill/run_skill；报「技能不存在/未知技能」后立即改用 "
                          "[工具目录] 的工具（域工具用 code_call 的 tools.<name>）完成任务，"
                          "不要转去翻源码查原因。")
                    parts.append(_rank_hint)
                    capture_items.append({"kind": "skill_directory", "text": _rank_hint,
                                          "chars": len(_rank_hint),
                                          "source_ref": "skill:directory"})
                _skill_resolved = best if hit else ""
                # P1-1（2026-12-28）：候选快照 = 目录全集（可用技能）+ 真实排序分 +
                # 曝光标记（本轮被注入正文 或 进入 [技能目录]）。旧实现读预选 report 的
                # `skill_catalog.candidates`——该字段随预选退役已无写点 ⇒ 恒空，漏斗
                # 指标永久空转且 fail-soft 静默。这里直接由 prefetch 已有数据组装（零 LLM）。
                _score_of = {str(n): float(s) for s, n in (ranked_pairs or [])}
                _exposed = set(_injected_names) | set(_rank_names)
                _seen_cand: set = set()
                for _c in (cands or []):
                    if not isinstance(_c, dict):
                        continue
                    _nm = str(_c.get("name") or "").strip()
                    if not _nm or _nm in _seen_cand or not _c.get("available", True):
                        continue
                    _seen_cand.add(_nm)
                    _reasons = []
                    if _nm in _injected_names:
                        _reasons.append("injected")
                    elif _nm in _rank_names:
                        _reasons.append("directory")
                    _skill_candidates.append({
                        "skill_id": _nm, "version": "",
                        "base_score": round(float(_score_of.get(_nm, 0.0)), 3),
                        "exposed": _nm in _exposed, "reasons": _reasons})
                blocks.append({"kind": "skill", "injected": hit,
                               "chars": _skill_chars if hit else 0,
                               "_probe": _skill_probe,
                               "relevance": best_score,
                               "name": best or "", "names": list(_injected_names),
                               "tier": tier_of_best or "",
                               "rank_hint": list(_rank_names),
                               "reason":
                                   (f"多技能注入 {len(_injected_names)} 个："
                                          f"{'、'.join(_injected_names)}（编排提醒已附）"
                                          if len(_injected_names) >= 2
                                    else (f"命中技能 {best}（BM25 {tier_of_best} 段 "
                                          f"得分 {best_score:.1f}，有标的={has_entity}）"
                                          if (hit and _bm25_used)
                                          else (f"命中技能 {best}（词典分 {best_score}"
                                                f"，有标的={has_entity}）" if hit
                                          else (f"未注入正文（最佳候选 {best or '无'} "
                                                f"{tier_of_best or '-'} 段得分 "
                                                f"{float(best_score or 0):.1f}）；"
                                                f"[技能目录] 已列 "
                                                f"{len(_rank_names)} 个可 read_skill 的技能"))))})
            except Exception as e:
                logger.debug("[prefetch] 技能匹配失败（fail-open）: %s", e)
                blocks.append({"kind": "skill", "injected": False, "chars": 0,
                               "reason": f"匹配异常（fail-open）: {e}"})
        # 长期记忆（W-25，2026-12-26 补回）：只跨会话 long_term_memory 一段，不带会话近史
        # （近史已在 agent.messages 里；跨会话偏好/事实无其它通道）。
        _lt_txt, _lt_blk = _long_term_memory_block(getattr(self, "memory", None), message)
        if _lt_txt:
            parts.append(_lt_txt)
        if _lt_blk:
            if _lt_txt and isinstance(_lt_blk, dict):
                _lt_blk["_probe"] = _lt_txt
            blocks.append(_lt_blk)
        # RAG 命中（参考资料）——与长期记忆同为**常驻注入块**：
        # 知识库命中属"参考资料"，不构成"执行判断污染"（当初转 planner-only 的理由），
        # 故回到主任务、不带 [PLANNER_ONLY] 标记（2026-12-26）。
        _rag_txt, _rag_blk, _rag_cap = _rag_block(
            getattr(self, "retriever", None), message, session_id,
            getattr(self, "memory", None), resolve_info)
        if _rag_txt:
            parts.append(_rag_txt)
        if _rag_blk:
            if _rag_txt and isinstance(_rag_blk, dict):
                _rag_blk["_probe"] = _rag_txt
            blocks.append(_rag_blk)
        if _rag_cap:
            capture_items.append(_rag_cap)
        # 只提醒不拦（2026-12-28 P0-3）：对比型中文名这类"该覆盖但无法零成本确定性
        # 核对"的意图（无代码锚 ⇒ delivery_verdicts 无法参与），拼一条【交付提醒】
        # 块提醒模型两侧分别覆盖。**不进** deliver_verdicts/uncovered ⇒ 不触发回炉。
        # 2026-12-28 审核修正：按本轮域门控（`_dom` 为空才回退全声明域）——原先
        # 传 None 恒走全域，代码域问句（"对比 Python 和 Go"）也会被塞入金融交付提醒。
        try:
            from .domain_packs import wiring as _wiring_sn
            _sn_items = _wiring_sn.soft_notes(_dom or None, _user_q)
        except Exception:
            _sn_items = []
        if _sn_items:
            _sn_txt = "【交付提醒】\n" + "\n".join(f"- {_x}" for _x in _sn_items)
            parts.append(_sn_txt)
            blocks.append({"kind": "delivery_note", "injected": True,
                           "chars": len(_sn_txt), "_probe": _sn_txt,
                           "reason": "软提醒（只提醒不拦，不参与回炉判定）"})
        # W-26（2026-12-26）：trace 里 `injected=True` 必须是**真值**——块的正文
        # 必须真出现在最终 task 文本里，否则一律回写 False 并记原因。
        # 背景：块构造点与 parts 入盘点分散在七八处，历史上有"块标注入但正文没进
        # 上下文"的谎报（如块 injected 为 True 而对应 _txt 为空 ⇒ parts 未 append）。
        # 判据用块自带的 `_probe`（该块首段实际准备入盘的文本）做子串比对；
        # 无 probe 的块（结构性/纯留痕块）不参与断言。校验后统一 pop 掉 `_probe`
        # 再落 report，避免污染 trace JSON。
        _final_task = ("\n\n".join(parts) + f"\n\n[用户问题]\n{_user_q}"
                       if parts else _user_q)
        for _b in blocks:
            if not isinstance(_b, dict):
                continue
            _probe = str(_b.pop("_probe", "") or "").strip()
            if not _b.get("injected"):
                continue
            if _probe and _probe[:80] not in _final_task:
                _b["injected"] = False
                _b["chars"] = 0
                _b["reason"] = ((_b.get("reason") or "")
                                + "｜W-26 真值断言：正文未出现在最终 task，注入标记回写为假")
        report = {
            "blocks": blocks,
            "injected_kinds": [b["kind"] for b in blocks if b.get("injected")],
            "dropped_kinds": [b["kind"] for b in blocks if not b.get("injected")],
            "chars_total": sum(len(p) for p in parts),
            "elapsed_ms": round((_time.perf_counter() - _t0) * 1000, 2),
            "skill_force_tools": list(dict.fromkeys(force_tools)),
            "skill_resolved": _skill_resolved,
            "skill_candidates": _skill_candidates,
            "capture_items": [
                {**{k: v for k, v in c.items() if k != "text"},
                 "text": _mask_excerpt(c.get("text") or ""),
                 "content_sha": _capture_sha(c.get("text") or "")}
                for c in capture_items
            ],
        }
        if not parts:
            return _user_q, report
        return _final_task, report

    # 同步执行（worker 线程内跑）
    def _run_sync(self, message: str, session_id: str) -> str:
        bind_run_session(session_id)  # to_thread 换线程，重新绑定钩子表
        # 队列入口沿用其 UUID，使停止位与钩子表使用同一身份；直调才分配 turn ID。
        from .qd_hooks import ensure_run_id
        _run_id = ensure_run_id(session_id)
        # A-01（更正）：同会话串行化在 **本线程（T2）** 内用 threading.Lock
        # 实现 —— 覆盖超时孤儿 run（asyncio.Lock 在 chat 层会在取消时提前释放）。
        # A-02 方向2：run 真正结束（含超时后的孤儿 run 自然结束）时
        # 释放锁 + 清理会话钩子表。超时取消时 message_queue 的 `_run_with_events`
        # 已跳过 unregister（保留钩子让 step 探针读到本 run 停止位协作自停），此处是
        # 最终清理点，避免钩子泄漏被后续线程误读（误停止）。try/finally 覆盖所有路径。
        # A-01（更正）+ P1-2（2026-12-28）：取锁统一走 `_acquire_session_lock` —— 它在
        # acquire **之前**登记在途，淘汰侧据此跳过本会话；超时/异常都会回滚在途登记。
        lk = self._acquire_session_lock(session_id, run_id=_run_id)
        if lk is None:
            try:
                unregister_run_hooks(session_id)
            except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                _warn_once("qd_service.py:1654", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
            try:
                from .qd_hooks import clear_stop_run
                clear_stop_run(_run_id)
            except Exception as e:
                logger.warning("[session] 清理停止标记失败: %s: %s",
                               type(e).__name__, e)
            return ("[会话繁忙] 该会话上一个任务仍在执行（可能已卡死）；本次未执行。"
                    "请稍后重试，或先发送停止指令。")
        # D-A 修（2026-12-31）：等锁期间被停止 → 拿到锁后必须释放锁再返回，
        #   否则锁泄漏（finally 在下方 try 块，本 return 在 try 之前）。
        if _run_id:
            try:
                from .qd_hooks import is_stop_requested_run as _stop_req
                if _stop_req(_run_id):
                    logger.info("[session] 本 run 在等锁期间已被放弃，跳过执行: %s",
                                _run_id)
                    self._release_session_lock(session_id, lk)
                    try:
                        unregister_run_hooks(session_id)
                    except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                        _warn_once("qd_service.py:1675", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
                    try:
                        from .qd_hooks import clear_stop_run
                        clear_stop_run(_run_id)
                    except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                        _warn_once("qd_service.py:1680", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
                    return ""
            except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                _warn_once("qd_service.py:1683", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
        agent = None                 # 供 finally 清 `_plan_prerun`（防跨 run 残留）
        # S-1 修（2026-12-31）：原 service 路径注册 step_checks 无人消费——
        #   SDK 路径停止位已由 _SdkStopHooks.on_llm_start 接管（F1），死注册删除。
        try:
            # 实体解析（接线）：chat 阶段等价物，取数之前
            # 澄清优先（base.ResolveResult 契约）：拿不到准确信息就**反问**，绝不猜着执行。
            # 代价不对称——猜错标的/猜错时间窗 ⇒ 整份结论作废甚至据此下单；反问只花一轮。
            resolve_info: Optional[dict] = None
            try:
                from .resolvers.bridge import resolve as _resolve, clarify_enabled
            except ImportError:
                try:
                    from .resolvers.bridge import resolve as _resolve, clarify_enabled
                except ImportError:
                    _resolve, clarify_enabled = None, None      # type: ignore
            if _resolve is not None:
                try:
                    resolve_info = _resolve(message)
                except Exception as e:      # fail-open（bridge 内部已兜一层，这里是双保险）
                    _warn_once("resolver",
                               "[resolver] 解析不可用（已忽略，fail-open）: %s: %s",
                               type(e).__name__, e)
                    resolve_info = None
                if resolve_info and resolve_info.get("clarify") and clarify_enabled():
                    logger.info("[resolver] 澄清反问（不进执行）: %s",
                                str(resolve_info["clarify"])[:80])
                    try:
                        from .resolvers.bridge import context_block
                        _cb = context_block(resolve_info)
                    except Exception:
                        _cb = ""
                    return (str(resolve_info["clarify"]) + (("\n\n" + _cb) if _cb else ""))
            agent = self._get_agent(session_id)
            # Step 0（2026-12-13）：declared_calls 由本轮 prefetch 技能注入产生，
            # 必须在本轮预选/prefetch **之前**清空；放 _run_inner 会清掉刚注入的声明。
            # 只增不清会让上一轮的技能声明永久参与偏离检测（评审实测）。
            try:
                agent._qd_declared_calls = {}
            except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                _warn_once("qd_service.py:1723", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
            # ★ 把**用户原始问题**挂在 agent 上，供工具预选使用。
            #   预选绝不能用 prefetch 增强后的 task：那里面塞着记忆/RAG/技能块，
            #   实测把"今天北京天气"的预选 goal 带成了"个股综合分析"（历史记忆是
            #   个股分析）⇒ 点名 7 个股票工具 ⇒ 该任务 token +136%。这是"预选不稳定"
            #   的真正成因之一——不是模型随机，是**输入被上下文污染**。
            try:
                agent.last_user_query = message
                # 供收尾格式化（formatters）选 domain / 填实体，避免再解析一次
                agent.last_resolve_info = resolve_info or {}
                # 技能对象挂给 agent 供预选构**技能目录**（ skill 进预选，
                # 同 last_user_query 范式）：技能体系在服务侧，预选在 agent 侧。
            except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                _warn_once("qd_service.py:1736", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
            # ★ 2026-12-26：原「[PLANNER_ONLY] 先于 run 前预跑 + 挂 _planner_context」
            #   随外部规划器退役整体删除——构造出的 5 类块会被下方剥离，任何 LLM 都
            #   读不到（纯检索浪费 + trace 谎报 injected）。现只有 RAG 在 _prefetch 内
            #   直接注入主任务（见 _prefetch 尾部的 _rag_block）。
            # ★★ 2026-12-28（P1-1）：原「skill 进预选：预选先于 prefetch，技能当强提示
            #    覆盖关键词 top-1」随预选退役删除——`report["skill"]` 已不产出，
            #    skill_hint 恒空 ⇒ 该强提示通道不存在。技能选择回到 prefetch 内的
            #    BM25/关键词相关性（+ 显式点名），单一来源。
            _run_message = message
            try:
                _pre = agent.plan_prerun(message) or {}
                # 短追问（继续/接着…）已被 plan_prerun 内联上一轮目标：
                # 进 agent 的任务用内联文本，模型才知道"继续什么"。
                _run_message = str(_pre.get("run_message") or message)
            except Exception as e:
                # P0-6（2026-12-28）：预跑失败不再"裸跑"。
                # plan_prerun 同时承担 reset_run_activation + 域路由 + 续问内联；任一步
                # 抛异常都会让本轮**无域事实、上轮按需层激活残留**（挤占 FIFO 名额），
                # 卡片装配/交付清单按空域退化，而此前只有一条 warn-once。兜底只重建
                # 可确定性完成的两件事（reset + 路由），续问内联依赖路由结论，失败时
                # 无法安全重建；降级事实落 trace 供事后对账（不加用户可见尾注）。
                _warn_once("preselect",
                           "[preselect] run 前预跑失败（降级重建 reset+路由）"
                           ": %s: %s", type(e).__name__, e)
                try:
                    agent._tool_face.reset_run_activation()
                except Exception as _re:
                    logger.debug("[preselect] 降级 reset 失败: %s: %s",
                                 type(_re).__name__, _re)
                _doms: list = []   # 2026-12-31：域路由已随 qd_plan 退役，降级按空域继续
                try:
                    agent._qd_run_domains = list(_doms)
                    agent._qd_pending_run_domains = list(_doms)
                    agent._plan_prerun = True
                    # 审核修正（2026-12-28）：预跑中途失败时 last_plan_report 可能仍是
                    # 上一轮的旧报告（含旧 domains/route_signal），会污染本轮 trace/诊断。
                    agent.last_plan_report = {}
                except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                    _warn_once("qd_service.py:1775", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
                try:
                    if getattr(agent, "trace", None) is not None:
                        agent.trace.emit("plan_prerun_degraded", domains=list(_doms),
                                         error=f"{type(e).__name__}: {e}"[:200])
                except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                    _warn_once("qd_service.py:1781", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
            # ★ 阶段4（影子）：技能选择事件链（fail-soft，不换排序）。
            #   P1-1（2026-12-28）：候选快照必须等 prefetch 产出（目录全集 + 真实排序分 +
            #   曝光标记）后再落——旧实现在 prefetch **之前**读预选 report 的
            #   `skill_catalog.candidates`（随预选退役已无写点）⇒ 恒空、漏斗永久空转。
            #   选择事件移到 `_prefetch` 之后（见下），版本在选择时刻冻结（§6.2）。
            agent._skill_event_id = None
            # P1-1（2026-12-28 恒空契约清理）：原 `_qd_plan_flags`（g/f 两态）与
            # `forge_refs`（F 模式参考卡）已删——它们读的 `report["skill"]/["plan_mode"]/
            # ["reference_skills"]` 预选退役后不再产出（恒空/恒 False）⇒ g 恒 True
            # 会永久关掉 BM25 auto 技能注入、f 恒 False 让参考卡分支永不执行。
            # 状态位本身也失去意义（plan 已不产技能结论），删字段而非留恒空桩。
            task, prefetch_report = self._prefetch(_run_message, session_id, resolve_info)
            task = re.sub(r'\n{3,}', '\n\n', task).strip()
            # ★ 阶段4（P1-1 2026-12-28）：选择事件在 prefetch 之后落——候选快照取
            #   prefetch 产出的 `skill_candidates`（目录全集 + 真实排序分 + 曝光标记，
            #   零 LLM），"选中"= 本轮实际注入的技能（预选退役后无 planner 点名）。
            try:
                import uuid as _uuid
                from .skill_state import skill_events as _se
                from .skill_state import skill_registry as _sr
                _sel_name = str(prefetch_report.get("skill_resolved") or "")
                _sel = ""
                _sel_ver = ""
                if _sel_name:
                    _sel = _sr.resolve_skill_id(getattr(agent, "skills", None), _sel_name)
                    _sel_ver = _sr.get_active_version(_sel) or ""
                agent._skill_event_id = _se.record_selection(
                    request_id=_uuid.uuid4().hex,
                    session_id=session_id,
                    query=message,
                    candidates=prefetch_report.get("skill_candidates") or [],
                    selected_skill_id=_sel, selected_version=_sel_ver)
            except Exception as e:
                logger.debug("[skill-events] 选择事件记录跳过(fail-open): %s: %s",
                             type(e).__name__, e)
            # ★ 阶段4（续）：实际注入的技能标记到事件——选中与注入是两个状态
            #   （§6.2 漏斗第③段）。
            try:
                _ev = getattr(agent, "_skill_event_id", None)
                _inj = str(prefetch_report.get("skill_resolved") or "")
                if _ev and _inj:
                    from .skill_state import skill_events as _se2
                    from .skill_state import skill_registry as _sr2
                    _inj_id = _sr2.resolve_skill_id(getattr(agent, "skills", None), _inj)
                    _se2.mark_injected(_ev, _inj_id,
                                       _sr2.get_active_version(_inj_id) or "")
            except Exception as e:
                logger.debug("[skill-events] 注入标记跳过(fail-open): %s: %s",
                             type(e).__name__, e)
            try:
                agent.trace_prefetch(prefetch_report)   # 预取留痕（排查"为什么它会这么说"）
            except Exception as e:
                logger.debug("[prefetch] 留痕失败（不影响主流程）: %s", e)
            try:
                from .chain import experience_capture as _ec
                from .chain import evaluation_store as _evs2
                _caps = (_ec.capture_from_report(prefetch_report,
                                                 session_id=session_id)
                         if _evs2.enabled() else [])
            except Exception as e:
                logger.debug("[experience-capture] 前端捕获跳过(fail-open): %s: %s",
                             type(e).__name__, e)
                _caps = []
            try:
                from .chain import evaluation_store as _evs
                if _evs.enabled():
                    _reason = {}
                    for _b in (prefetch_report.get("blocks") or []):
                        _k = str(_b.get("kind") or "")
                        if _b.get("injected") and _k and _k not in _reason:
                            _reason[_k] = str(_b.get("reason") or "")[:120]
                    # P1-5②（2026-12-15 曝光 kind 索引修正）：原 _k=_cap_kinds[_i] 用
                    # capture_items 的 kind 按 _caps 的下标取——两份清单顺序/长度不同即错位；
                    # 改为按 _caps 自身 source_kind 查 reason（清单内自洽，不跨清单索引）。
                    _items = []
                    for _i, c in enumerate(_caps):
                        _it_kind = str(c.get("source_kind") or "")
                        _items.append({
                            "kind": _it_kind,
                            "injected": True,
                            "chars": int((c.get("normalized_content") or {}).get(
                                "chars") or 0),
                            "position": _i,
                            "experience_id": str(c.get("experience_id") or ""),
                            "content_sha": str(c.get("content_sha") or ""),
                            "source_ref": str(c.get("source_ref") or ""),
                            "reason": _reason.get(_it_kind, "")})
                    _bundle_id = _uuid.uuid4().hex
                    _bundle_sha = _evs.fingerprint("|".join(sorted(
                        str(c.get("content_sha") or "") for c in _caps)))
                    _evs.record_exposure(
                        request_id=_uuid.uuid4().hex, session_id=session_id,
                        subject="", subject_kind="",
                        prompt_sha=_evs.fingerprint(task),
                        model_name=str(getattr(agent, "model", "") or ""),
                        skill_id=str(prefetch_report.get("skill_resolved") or ""),
                        exposure_stage="injected",
                        experience_ids=[str(c.get("experience_id") or "")
                                        for c in _caps if c.get("experience_id")],
                        exposure_items=_items,
                        bundle_id=_bundle_id,
                        bundle_sha=_bundle_sha,
                        position=0,
                        token_budget=int(prefetch_report.get("chars_total") or 0),
                        domain="")
            except Exception as e:
                logger.debug("[eval-store] 曝光事件跳过(fail-open): %s: %s",
                             type(e).__name__, e)
            try:
                from .chain import evaluation_store as _evs2
                if _evs2.enabled():
                    for _cand in _caps:
                        _evs2.register_experience(**_cand)
            except Exception as e:
                logger.debug("[experience-capture] 前端经验登记跳过(fail-open): %s: %s",
                             type(e).__name__, e)
            status, text = agent.run(task)
            # P1-1（2026-12-19）：按 RunStatus 判停止，不再拿内核类名当契约。
            # qd_agent._run_inner 已把 _ProbeInterrupt 归一为 interrupted。
            if status == RunStatus.INTERRUPTED.value:
                return ""  # 用户停止：安静收尾（与旧请求停止语义一致）
            # P1-3（2026-12-13）：grounding_failed 服务层兜底——数字违规答复
            # 原样下发（用户拿到编造数字无人拦），照 banned 路径替换成安全文案。
            if status == "grounding_failed":
                logger.warning("[run] 溯源门多次不合规，下发安全文案替原答复")
                return ("本轮结论未通过数字溯源校验——多个数值无法溯源，"
                        "疑似编造，不交付原始答复。请重新提问或稍后再试。")
            # 历史落记忆（best-effort）
            if self.memory is not None:
                try:
                    asyncio.run(self.memory.add(session_id, "user", message))
                    if _should_store_assistant(text):
                        asyncio.run(self.memory.add(session_id, "assistant", text))
                except Exception as e:
                    _warn_once("memory_write", "[memory] 历史写入失败（fail-open）: %s", e)
                    _MEM_FAILS["n"] += 1
                    if _MEM_FAILS["n"] % 100 == 0:   # M6：周期性重告警（防长故障期静默）
                        logger.warning("[memory] 历史写入已连续失败 %d 次（最近: %s）",
                                       _MEM_FAILS["n"], e)
            return text or ""
        finally:
            # 最终清理（P1-1 run_id 键后）：先释放同会话锁，再按 run_id 删本 run 钩子——
            # unregister 只删本 run 键，不再误删邻居 run（旧 session 键误覆盖语义已消除）。
            # unregister 按 run_id 键删本 run 钩子（P1-1 后不再误删邻居 run——旧"session 键误覆盖"
# 语义已随 run_id 键消除）
            # 误读才会「误停止」，故此处无脑清理优于泄漏）。
            try:
                self._release_session_lock(session_id, lk)
            except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                _warn_once("qd_service.py:1931", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
            # 清一次性标记（skill 进预选）：run 中途异常/用户停止时
            # `_run_inner` 可能根本没跑到消费点 ⇒ 标记残留会让**下一次** run
            # 跳过 reset+预选（上轮激活残留 + 无技能提示），是跨 run 污染源。
            if agent is not None:
                try:
                    agent._plan_prerun = False
                except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                    _warn_once("qd_service.py:1939", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
            try:
                unregister_run_hooks(session_id)
            except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                _warn_once("qd_service.py:1943", "【qd_service.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
            try:
                from .qd_hooks import clear_stop_run
                clear_stop_run(_run_id)
            except Exception as e:
                logger.warning("[session] 清理停止标记失败: %s: %s",
                               type(e).__name__, e)

    # 对外契约：agent.chat(message, session_id=...)
    async def chat(self, message: str, session_id: str = None, **kwargs):
        # ★ 空/legacy 'default' 一律派生独立桶（唯一真源
        #   session_names），避免一次性脚本/定时播报写进交互会话的历史。
        session_id = normalize_session_id(session_id, source="adhoc")
        # A-01（更正）：同会话串行化下沉到 `_run_sync`（T2 工作线程）内
        # 用 threading.Lock 实现 —— 若把锁放在此处用 asyncio.Lock，超时取消会让
        # `async with` 释放锁，孤儿 run 的 T2 线程逃逸串行化，与后续同会话 run 并发
        # 交错改同一 QDAgent 实例。此处只负责派发，串行化交由 `_run_sync` 完成。
        content = await asyncio.to_thread(self._run_sync, message, session_id)
        return _AgentResponse(content)


class _AgentResponse:
    """兼容旧 AgentResponse 的最小契约（message_queue/cli 只读 .content）。"""
    def __init__(self, content: str, **extra):
        self.content = content
        self.__dict__.update(extra)

    def to_dict(self) -> dict:
        return {"content": self.content}

