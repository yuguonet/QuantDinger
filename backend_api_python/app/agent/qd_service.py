# -*- coding: utf-8 -*-
"""QDAgentService —— 对外服务门面（一步到位对接层）。

职责：
  1. 会话管理：session_id → QDAgent（多轮上下文天然延续 mimoagent messages）
  2. 模型构建：mimoagent models 三协议原生（OpenAI 兼容端点走 chat 协议）
  3. 自动预取（v2 功能对账承诺）：run 前把记忆近史 + RAG 命中拼进任务上下文，
     与旧注入管线体验等价；模型还可经 search_knowledge 工具主动再检索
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
from typing import Any, Optional

from . import mimo_boot

from .runtime.env import get_environment

from .qd_agent import QDAgent, QDAgentConfig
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


_STOCK_CODE_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")  # A股代码（前后非数字防前缀碰瓷）


def _relevance(query: str, text: str) -> int:
    """粗相关度：query 的词/中文二元组在 text 中的命中数（预取防污染闸门）。

    P0-b（2026-12-03）代码硬约束：query 含 6 位股票代码时，text 必须**完整
    含至少一个** query 中的代码，否则直接 0 分。背景：二元组（"30""24"
    "防守""进攻"）在无关历史里也极易凑满 2 分闸门——实测 trace 10691，含代码
    提问时旧播报/旧结论被误注入；问某只票时，只有真正谈过同一只票的历史
    才算相关（代码完整匹配是必要条件，不单独充分，仍需二元组 ≥2）。无代码
    query 行为与旧版完全一致。数字边界用前后非数字断言："3003240" 不算
    含 "300324"。"""
    q = (query or "").lower()
    t = (text or "").lower()
    if not q or not t:
        return 0
    codes = set(_STOCK_CODE_RE.findall(q))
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


def _memory_block(memory, message: str, session_id: str) -> tuple[str, dict, dict]:
    """会话记忆近史块。

    相关度闸门：无关历史不注入（2026-10-01 文不对题回归:问跑马灯被旧股票记忆
    带偏成行情跑马灯）。单一入三出：(text, block_dict, capture_item)。
    fail-open 任何异常返回 ("",{},None)。
    """
    if memory is None:
        return "", {"kind": "memory", "injected": False, "chars": 0,
                    "reason": "memory 未构造"}, None
    try:
        # P0-5（2026-12-13）：长期记忆独立检索——不依赖会话近史 hist（hist 空也召回）。
        _lt_lines = []
        try:
            _lt = _mem_read("lt_search",
                          memory.search(message, limit=3,
                                       session_id="long_term_memory"), [])
            for _r in _lt[:3]:
                _c = str(_r.get("content", ""))
                if _c and _relevance(message, _c) >= 2:
                    _lt_lines.append("- " + _clip(_c, 200))
        except Exception:
            pass
        hist = _mem_read("hist", memory.get_history(session_id, limit=6))
        if not hist and not _lt_lines:
            return "", {"kind": "memory", "injected": False, "chars": 0,
                       "reason": "会话近史与长期记忆均为空"}, None
        # P0-5 修复（2026-12-13）：近史 block 与长期记忆**拆开过闸**。
        # 旧实现把长期记忆挂在 hist 相关度闸门之后：hist 为空时 block="" →
        # score=0 → 提前 return，_lt_lines 永远到不了注入段（新会话/首轮失效）。
        # 现在：近史自己过 _relevance>=2；_lt_lines 已在顶部逐条过闸，独立放行。
        lines = []
        for m in hist:
            _role = getattr(m, "role", "user")
            _content = str(getattr(m, "content", ""))
            if _role == "assistant":
                lines.append(f"- {_role}: {_history_headline(_content)}")
            else:
                lines.append(f"- {_role}: {_clip(_content, 200)}")
        hist_block = "\n".join(lines)
        hist_score = _relevance(message, hist_block) if hist_block else 0
        hist_ok = bool(hist_block) and hist_score >= 2
        if not hist_ok and not _lt_lines:
            return "", {"kind": "memory", "injected": False, "chars": len(hist_block),
                        "relevance": hist_score,
                        "reason": f"近史相关度 {hist_score} < 2 且无长期记忆命中"}, None
        out_parts = []
        blocks_info = []
        if hist_ok:
            out_parts.append("[会话记忆近史]\n" + hist_block)
            blocks_info.append({"kind": "memory", "injected": True,
                                "chars": len(hist_block), "reason": "近史相关度达标"})
        if _lt_lines:
            _lt_text = "\n".join(_lt_lines)
            out_parts.append("[长期记忆·需本轮复核]\n" + _lt_text)
            blocks_info.append({"kind": "long_term_memory", "injected": True,
                                "chars": len(_lt_text),
                                "reason": "长期记忆独立命中（已逐条过相关度闸）"})
        out_text = "\n".join(out_parts)
        cap = {"kind": "memory", "text": out_text, "chars": len(out_text),
               "source_ref": (f"session:{session_id}" if hist_ok
                              else "long_term_memory")}
        return out_text, {"kind": "memory", "injected": True,
                          "chars": sum(b["chars"] for b in blocks_info),
                          "relevance": hist_score,
                          "reason": ("近史+长期记忆均命中" if hist_ok and _lt_lines
                                     else ("近史相关度达标" if hist_ok
                                           else "仅长期记忆命中（近史为空/不相关）"))}, cap
    except Exception as e:
        return "", {"kind": "memory", "injected": False, "chars": 0,
                    "reason": f"召回异常（fail-open）: {e}"}, None


# 指代/追问词面（T3① 补码闸门）：只有这类问句才允许把上一轮标的码拼进检索 query。
# 【2026-12-24 用户实证】`写一段跑马灯代码并运行` 被拼成 `…（标的 002292）`
#   ⇒ RAG/FTS 与记忆检索按股票口径召回，整轮被跨域污染。根因：旧判据只有
#   「无 6 位码 ∧ resolver 未解析」，把**与股票无关的新问句**也当成指代追问。
_FOLLOWUP_RE = re.compile(
    r"它|该股|该票|这只|那只|这支|那支|这个股|那个股|上面|刚才|之前|上轮|"
    r"再|继续|接着|还有呢|怎么样|如何|还能|还会|能否"
)


def _followup_allows_code(message: str) -> bool:
    """本问句是否「指代/追问」——是才允许补上一轮标的码。

    两道闸（缺一不可）：
      ① 域闸：分类器判出的域必须是 `NO_DOMAIN`（general）或 finance。判成 code /
         data 等其它具体域 ⇒ 与股票无关，直接拒绝（跑马灯类代码任务在这里被挡）。
      ② 词面闸：问句须含指代/追问词（"它/那只/再分析/继续…"）。新问句即使属于
         finance（"明天买什么股?"）也不补码——那是全市场筛选，不是问上一只票。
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
    if dom and dom not in (NO_DOMAIN, "finance"):
        return False
    return bool(_FOLLOWUP_RE.search(message))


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
    _has_code = bool(re.search(r"(?<!\d)\d{6}(?!\d)", message or ""))
    _resolved_code = str((resolve_info or {}).get("entity_code") or "").strip()
    if (memory is not None and not _has_code and not _resolved_code
            and _followup_allows_code(message)):
        try:
            _hist = _mem_read("hist", memory.get_history(session_id, limit=6)) or []
            _codes = re.findall(r"(?<!\d)(\d{6})(?!\d)", " ".join(
                str(getattr(m, "content", "") or "") for m in _hist))
            if _codes:
                _rag_query = message + "（标的 " + _codes[-1] + "）"
        except Exception:
            pass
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


def _case_block(message: str) -> tuple[str, dict, dict]:
    """few-shot 金例注入块（case_memory 机制）。

    选例按任务类型标签加权；incorrect 硬排除、pending 降权，由 case_memory 模块保证。
    fail-open 任何异常返回 ("",{},None)。
    """
    try:
        from .utils import case_memory as _cm
        if not _cm.case_memory_enabled():
            return "", {"kind": "case", "injected": False, "chars": 0,
                       "reason": "CASE_MEMORY_ENABLED=0 关闭"}, None
        tags = _cm.classify_case_tags(message)
        cases = _cm.retrieve_cases(message, top_k=_cm.CASE_INJECT_TOP_K,
                                    tags=tags or None)
        blk = _cm.format_case_injection(cases)
        if not blk:
            return "", {"kind": "case", "injected": False, "chars": 0,
                       "relevance": len(cases),
                       "reason": (f"无达标案例（相似度<阈值，宁缺毋滥；"
                                 f"标签：{'/'.join(tags) or '未分类'}）")}, None
        cap = {"kind": "case", "text": blk, "chars": len(blk),
               "source_ref": f"case:n{len(cases)}"}
        return blk, {
            "kind": "case", "injected": True, "chars": len(blk),
            "relevance": len(cases),
            "reason": f"命中 {len(cases)} 条相似案例（标签：{'/'.join(tags) or '未分类'}）",
        }, cap
    except Exception as e:
        return "", {"kind": "case", "injected": False, "chars": 0,
                    "reason": f"注入异常（fail-open）: {e}"}, None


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


def _planner_only_blocks(message: str, resolve_info: Optional[dict], session_id: str,
                         retriever=None, memory=None) -> tuple[str, dict]:
    """构造全部 [PLANNER_ONLY] 块（resolve / finance_discipline / memory / rag / case）。

    单一入口：预选前（规划器）与 _prefetch（主 agent 任务）共用同一份构造结果，
    解决"规划器读上下文但上下文由 prefetch 产出"的时序错位（prefetch 又依赖
    预选产出的 skill_hint ⇒ 不能简单换序）。块函数均为纯读 + fail-open，重复
    构造会二次查 memory/retriever ⇒ 这里构造一次，两处复用。

    Returns:
        (正文, kinds 映射)。正文各段以 [PLANNER_ONLY] 标记开头，与 _prefetch
        原拼装格式逐字一致；kinds 供调用方按 kind 拼接/剔除。
        注（P3-6，2026-12-19）：原返回 `(正文, blocks, capture_items, kinds)` 的
        中间两项无任何消费方（blocks 由 _prefetch 自建、capture 从 kinds 取），
        已瘦身为两元组。
    """
    parts: list[str] = []
    kinds: dict[str, dict] = {}

    if resolve_info and resolve_info.get("ran"):
        try:
            from .resolvers.bridge import context_block
            _rb = context_block(resolve_info)
        except Exception:
            _rb = ""
        if _rb:
            parts.append("[PLANNER_ONLY]\n" + _rb)
            _blk = {"kind": "resolve", "injected": True, "chars": len(_rb),
                    "reason": "已识别实体/领域"}
            kinds["resolve"] = {"text": _rb, "block": _blk, "cap": None}

    # 多域（2026-12-19）：resolve 给单域，再用词面 hit_domains 补齐其余域；
    # 逐个注入 discipline 块。旧实现用 classify_domain 只取一个值，code+finance
    # 混合任务只会注入其中一个域的纪律。
    _doms: list[str] = []
    _d0 = str((resolve_info or {}).get("domain") or "").strip().lower()
    if _d0:
        _doms.append(_d0)
    try:
        from .routing import hit_domains
        for _d in hit_domains(message):
            _d = str(_d or "").strip().lower()
            if _d and _d not in _doms:
                _doms.append(_d)
    except Exception:  # noqa: BLE001 —— 词面失败不影响其它块
        pass
    _disc: list[str] = []
    for _dom in _doms:
        _name, _blocks = _domain_blocks(_dom, resolve_info)
        _fn = _blocks.get("discipline")
        if not _fn:
            continue
        _txt = _fn(_name)
        if _txt and _txt not in _disc:
            _disc.append(_txt)
    if _disc:
        _fd = "\n\n".join(_disc)
        parts.append("[PLANNER_ONLY]\n" + _fd)
        _blk = {"kind": "finance_discipline", "injected": True, "chars": len(_fd),
                "reason": "域纪律(多域合并,P1-A2外挂)"}
        kinds["finance_discipline"] = {"text": _fd, "block": _blk, "cap": None}

    _mem_txt, _mem_blk, _mem_cap = _memory_block(memory, message, session_id)
    if _mem_txt:
        parts.append("[PLANNER_ONLY]\n" + _mem_txt)
    kinds["memory"] = {"text": _mem_txt, "block": _mem_blk, "cap": _mem_cap}

    _rag_txt, _rag_blk, _rag_cap = _rag_block(retriever, message, session_id, memory,
                                              resolve_info)
    if _rag_txt:
        parts.append("[PLANNER_ONLY]\n" + _rag_txt)
    kinds["rag"] = {"text": _rag_txt, "block": _rag_blk, "cap": _rag_cap}

    _case_txt, _case_blk, _case_cap = _case_block(message)
    if _case_txt:
        parts.append("[PLANNER_ONLY]\n" + _case_txt)
    kinds["case"] = {"text": _case_txt, "block": _case_blk, "cap": _case_cap}

    if not parts:
        return "", kinds
    return "\n\n".join(parts), kinds


def _planner_context_text(planner_text: str) -> str:
    """把 [PLANNER_ONLY] 标记正文转成注入规划器的纯上下文（去标记、保留正文）。"""
    import re as _re
    return _re.sub(r"\[PLANNER_ONLY\]\n", "", planner_text or "").strip()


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


def _history_headline(text: str, limit: int = 120) -> str:
    """把旧 assistant 答案**降级成一行标题**（记忆近史专用，2026-10-21）。

    【为什么降级而不是原样注入】记忆近史里的 assistant 段是**上一轮的完整
    诊断**（Markdown 标题 + 结论表格 + 关键位）。原样注入有两个实测问题：

      ① **过时数字混入**：实测捕获（tmp/llm_capture_step2_20261021.jsonl 步 2
         user 第 125 行）注入的是半截表格
         `| **今日表现** | 跌停收盘（-9.96%），光头光脚大阴线 |`——
         而本轮实际是 **+2.83%**。system 自己的数字纪律明写「价格、前高/前低、
         均线、涨跌停等关键锚点**必须本轮复核**」，输入里却摆着上次的涨跌停。
      ② **身份不可辨**：旧答案与模型自己刚产出的最终答案**格式完全同构**
         （`## 标题` + `| 表格 |`）⇒ 模型无法快速判断这段是"历史"还是"本轮事实"。

    【保留什么、丢弃什么】**留标题行（含标的/周期/时点）、丢正文**：
      · 标题行承载了"上次分析过什么标的、什么周期"——这是续接（同一标的追问、
        周期变化）真正需要的上下文；
      · **时点**额外抽一次（`MemoryMessage` 只有 role/content、**无时间戳字段**，
        只能从旧答案正文的「分析时点/诊断日期」里正则捞）——模型据此判断这条
        历史有多旧，是否还值得参考；
      · 正文里的价格/涨跌幅/关键位**全部是旧时点的**，留着比不留更危险
        （模型会当锚点用），故一律不进上下文。
      · 2026-10-21 用户裁定：**只做降级，不加警示头尾**（保持注入块形态不变）。

    【无标题时怎么办】取首个非空行（并按 limit 截断）——旧答案没有 `##`
    标题时也不至于退化成空串（空串会让 `- assistant:` 成为无信息的空行）。
    """
    s = str(text or "").strip()
    if not s:
        return ""
    title = ""
    for line in s.split("\n"):
        ln = line.strip()
        if not ln:
            continue
        if ln.startswith("#"):
            ln = ln.lstrip("#").strip()
            if ln:
                title = _clip(ln, limit)
                break
        # 非标题行：首个非空行就是标题（模型答案通常第一行就是 ## 标题）
        title = _clip(ln, limit)
        break
    if not title:
        return ""
    # 时点抽取：优先「分析时点 / 诊断日期 / 时点」后的日期时间，其次任意日期
    stamp = ""
    m = re.search(r"(?:分析时点|诊断日期|时点)\s*[:：]?\s*"
                  r"(\d{4}-\d{2}-\d{2}(?:\s+\d{1,2}:\d{2})?)", s)
    if not m:
        m = re.search(r"(\d{4}-\d{2}-\d{2}(?:\s+\d{1,2}:\d{2})?)", s)
    if m:
        stamp = m.group(1)
    if stamp and stamp not in title:
        title = f"{title}（{stamp}）"
    return title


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
#   ③ 历史权重乘子（G）**已摘除**（阶段 5，§14.3）：
#      其数据源 `qd_agent_weights.layer='skill'` 实锤为死链（权重全 1.0 且
#      n=0、键名错配，阶段 0 基线）⇒ 乘子恒 1.0、白占一次快照查询。技能
#      效果反馈收敛到新链唯一读口 `skill_events.weight_of()`
#      （qd_skill_feedback，版本隔离 + 样本门槛 + 限幅 [0.9,1.1]），由预选
#      Top-K 池消费（`candidate_index.apply_feedback_rerank`，final = base ×
#      weight，只调序不过滤）——避免排序双账本。旧治理链（evaluator 写入 /
#      skill_brewer.maybe_revise / weight_hints 其余层）保留不动
#      （tool 层已于 2026-12-24 退役，weight_hints 现存 skill/chain/domain/domain_calib）。
#      本函数（关键词回落路径）回归纯确定性：注入阈值看本函数的原始分。
_SCOPE_SINGLE = ("单只", "个股", "目标股票")     # 个股类技能
_SCOPE_SCREEN = ("全市场", "筛选")              # 选股/全市场类
_INTENT_RULES = (
    # (query 动作词, 技能描述对应词, 加分)
    (re.compile(r"分析|诊断|研判|怎么样|怎么看|能不能买|走势"), re.compile(r"分析|诊断|研判"), 1),
    (re.compile(r"查询|查一下|查查|多少|现价|最新价|行情|报价|多少钱"), re.compile(r"查询|行情|最新|涨跌幅"), 1),
    (re.compile(r"策略|不出信号|为什么不出|卡在哪|参数|调参"), re.compile(r"策略|调试"), 1),
)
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
    except Exception:
        pass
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
    bonus = 0
    if has_entity:
        if any(w in desc_l for w in _SCOPE_SINGLE):
            bonus += 2
    elif any(w in desc_l for w in _SCOPE_SCREEN):
        bonus += 2
    for q_rx, d_rx, add in _INTENT_RULES:
        if q_rx.search(msg_l) and d_rx.search(desc_l):
            bonus += add
    return base + bonus


def _rank_skills(cands: list, keys, msg_l: str, has_entity: bool) -> list:
    """候选技能排序（纯确定性：词典分 + 范围/意图信号，无 LLM、无权重乘子）。

    2026-10-19 阶段 5（§14.3）：历史权重乘子摘除——数据源
    `qd_agent_weights.layer='skill'` 是死链（权重全 1.0 且 n=0，阶段 0
    实锤），且技能候选排序的反馈来源必须收敛到新链唯一读口
    `skill_events.weight_of()`（由预选 Top-K 池 `apply_feedback_rerank`
    消费：final = base × weight，只调序不过滤、冷启动恒等、限幅 [0.9,1.1]）。
    本函数是**预选不可用时的关键词回落路径**，保持纯确定性基线：排序稳定、
    可复现，也是反馈重排出问题时的对照基准。旧治理链（evaluator 写入 /
    skill_brewer.maybe_revise / weight_hints 其余层）保留不动
    （tool 层已于 2026-12-24 退役）。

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
        self._sessions: "OrderedDict[str, QDAgent]" = OrderedDict()
        # 会话级技能注入去重（降 token）：同会话已注入过的技能
        # 只发一行指针，不再每轮重复灌正文（5 轮 × 3000 字的重复实测存在）
        # D-12：改为**带容量上限的 LRU**。OrderedDict 的键顺序即热度
        # （尾=最近访问）；写入与淘汰一律经 `_skill_seen_for()`，不要在这里直接
        # setdefault —— 那会绕过上限，把 D-12 改回没做（有 AST 守卫盯着，见
        # tests/test_v6_skill_seen_lru.py::test_prefetch_does_not_use_bare_setdefault）。
        self._skill_seen: "OrderedDict[str, set]" = OrderedDict()
        # P1-5（2026-12-13）：plan 状态位按 session 隔离（此前 self._qd_plan_g/_f
        # 跨会话共享——两会话并发 G/S 混合互相污染）。
        self._qd_plan_flags: Dict[str, dict] = {}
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

    # 会话
    def _get_agent(self, session_id: str) -> QDAgent:
        key = str(session_id)
        with self._lock:
            agent = self._sessions.get(key)
            if agent is None:
                if self._model is None:
                    self._model = _build_default_model()
                agent = QDAgent(self._model, self._env, **self.agent_config)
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
            lk = self._session_locks.get(k)
            if lk is not None and lk.locked():
                continue                      # 活跃会话不逐
            self._sessions.pop(k, None)
            self._session_locks.pop(k, None)
            self._skill_seen.pop(k, None)
            self._qd_plan_flags.pop(k, None)  # 与 _sessions 同键、同 owner、同淘汰点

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
                # last=False ⇒ 淘汰队首（最久未访问）
                self._skill_seen.popitem(last=False)
            return seen

    # 自动预取（功能对账：RAG/记忆注入体验等价）
    def _prefetch(self, message: str, session_id: str,
                  resolve_info: Optional[dict] = None,
                  skill_hint: str = "",
                  forge_refs=None,
                  planner_prebuilt: Optional[tuple] = None) -> tuple[str, dict]:
        """拼装上下文并返回 (注入后任务文本, 留痕报告)。

        留痕报告（2026-10-01）记录每个候选块：注入/丢弃 + 字符数 + 原因，
        由 QDAgent.trace_prefetch 落 trace —— "为什么它会这么说"不再靠猜。

        resolve_info（2026-10-01 新增）：`resolvers/bridge.resolve()` 的产出。
        用于 ①注入已识别标的/领域 ②给技能选择提供"有没有标的"这个范围信号
        ③F2 返工（2026-10-17）：其 effective_input 含相对日就地标注（如「后天(2026-10-19)」），
        作为**模型看到的用户问题**下发，禁止模型自行口算相对日 ⇒ 消除日期幻觉。

        skill_hint（2026-10-17 新增，skill 进预选）：预选器 LLM 从**技能目录**
        里点名的技能名，作强提示覆盖 `_rank_skills` 的关键词 top-1。空串 =
        没有提示 ⇒ 与改造前完全一致（关键词选择仍是唯一路径）。

        planner_prebuilt（2026-12-06 新增）：预选前 `_planner_only_blocks` 的
        构造结果 (正文, kinds)。给出则复用（不二次查 memory/rag），
        None 则本函数自构造——直调入口（smoke）行为不变。
        """
        import time as _time
        _t0 = _time.perf_counter()
        # 规划器块：预选前已构造则复用，否则自构造（直调兼容）
        if planner_prebuilt is None:
            _, _pp_kinds = _planner_only_blocks(
                message, resolve_info, session_id,
                retriever=getattr(self, "retriever", None),
                memory=getattr(self, "memory", None))
        else:
            _, _pp_kinds = planner_prebuilt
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
        if "resolve" in _pp_kinds:
            parts.append("[PLANNER_ONLY]\n" + _pp_kinds["resolve"]["text"])
            blocks.append(_pp_kinds["resolve"]["block"])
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
        _prob_contract_block = _blocks.get("prob_contract")
        _pup_inject_block = _blocks.get("pup_inject")
        if _blocks:
            if _market_rules_block:
                _mr = _market_rules_block(_dom)
                if _mr:
                    parts.append(_mr)
                    blocks.append({"kind": "market_rules", "injected": True, "chars": len(_mr),
                                   "reason": "A股制度硬约束(涨跌停/T+1/买不进判定)"})
            if "finance_discipline" in _pp_kinds:
                parts.append("[PLANNER_ONLY]\n" + _pp_kinds["finance_discipline"]["text"])
                blocks.append(_pp_kinds["finance_discipline"]["block"])
            if _prob_contract_block:
                _pc, _pc_blk = _prob_contract_block()
                if _pc:
                    parts.append(_pc)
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
                                   "reason": "冻结基线当日T+1标定概率(%s)" % _ec})
        # 时间/实体增强后的用户问题（F2 返工）：解析器（TimeResolver 等）把
        # 相对日词**就地标注**进 effective_input（如「后天()」）。必须把它作为
        # 模型看到的用户问题下发——否则模型只拿原始问句自算相对日 ⇒ 幻觉（run10 H1）。
        # 原始 message 仅作各种匹配（技能/记忆相关度）与回落，避免被增强文本污染。
        _user_q = str((resolve_info or {}).get("effective_input") or "").strip() or message
        # memory block(单一入三出,已外置 _memory_block;预选前构造复用)
        _mem = _pp_kinds.get("memory") or {}
        if _mem.get("text"):
            parts.append("[PLANNER_ONLY]\n" + _mem["text"])
        if _mem.get("block"):
            blocks.append(_mem["block"])
        if _mem.get("cap"):
            capture_items.append(_mem["cap"])
        # skill block(提智点 A + skill 进预选)——保留内联,二期再拆:
        #    原因:本块带 self._skill_seen_for 的 LRU 副作用 + 三出文本/force_tools/
        #    skill_resolved,拆分要改返回契约且 LRU 缓存语义不能被破坏;当前保留但
        #    内联区域已与其它三块隔离,主流程可读。
        _skill_resolved = ""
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
                hint_used = False
                if skill_hint:
                    _hint = str(skill_hint).strip()
                    if _hint in {c.get("name") for c in cands if isinstance(c, dict)}:
                        best, hint_used = _hint, True
                        tier_of_best = "hint"
                    else:
                        logger.debug("[prefetch] 预选技能名不在目录，回落关键词选择: %s",
                                     _hint)
                hit = False
                # 注入判据：hint 指定 / BM25 高置信（tier=auto 且过量纲阈值）/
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
                # ★ 2026-12-23 口径（用户裁定）：**plan 是总规划器，没点名 = 不可用**。
                #   G 模式下 BM25 auto 不注入技能正文——12-22 去掉 `not g` 属错误裁定：
                #   它让技能正文与动态 plan_text 并存（同一个 run 两套执行指导），
                #   还会经 `_qd_declared_calls` 把 planner 没选中的技能参数当成偏离基线。
                #   保留的是"可发现"而非"可用"：不进正文，只落一行候选名单（见 _rank_hint），
                #   模型确需时自行 read_skill 取正文。
                _g = bool((self._qd_plan_flags.get(session_id) or {}).get("g", False))
                _primary_ok = bool(best) and (hint_used or (
                    not _g and (_bm25_auto or
                                (not _engine_used and best_score >= _SKILL_INJECT_MIN))))
                if not _primary_ok:
                    # 未注入时的判据快照（观测用）：没有这行就无法区分"没匹配到"
                    # 与"匹配到了被某道门拦下"，历史排查全靠猜（2026-12-22）。
                    logger.info("[prefetch] 技能未注入：best=%s tier=%s score=%.1f "
                                "hint=%s bm25_used=%s bm25_auto=%s plan_g=%s gate=%s",
                                best or "-", tier_of_best or "-", float(best_score or 0),
                                hint_used, _bm25_used, _bm25_auto,
                                bool((self._qd_plan_flags.get(session_id) or {}).get("g", False)),
                                _domain_ctx)
                seen = self._skill_seen_for(session_id)

                # 多技能候选编排（MiMo-Code skill-multi-injection
                #    语义）。三路汇成单一候选列表（保序去重，优先级 = 意图强度）：
                #    ① hint/高置信主技能（LLM 语义选择或 BM25 auto 段）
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
                # 边①（模式F）：注入参考技能卡——锻造轮要读参考正文借方法论；
                #   不受 _qd_plan_g 门限制（F 无单一选中技能，但要参考集）。
                for _rf in (forge_refs or []):
                    _rn = str(_rf or "").strip()
                    if _rn and _rn not in _inject_list:
                        _inject_list.append(_rn)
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
                if (not _g) and _bm25_used and _domain_ctx:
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
                                  "取数工具已在工具面可**直调**，无需 search_resources）")
                        _ptr = (
                            f"[技能指针：{_skill_name}] 正文本会话已注入过；"
                            f"要完整正文用 read_skill(name=\"{_skill_name}\"),"
                            f"只看某小节用 read_skill(name=\"{_skill_name}\", heading=\"…\")。{_ptr_tail}{_route}")
                        parts.append(_ptr)
                        _skill_chars += len(_ptr)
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
                    except Exception:
                        pass
                    parts.append(
                        f"[相关技能：{_skill_name}]\n{blk}\n"
                        f"（按序执行：技能已给出⇒**先走技能流程**；"
                        f"取数工具已在工具面可**直调**，无需 search_resources）")
                    _skill_chars += len(blk) + len(_skill_name) + 30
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
                          "不适用则忽略本目录，不要为了用技能而改题。")
                    parts.append(_rank_hint)
                    capture_items.append({"kind": "skill_directory", "text": _rank_hint,
                                          "chars": len(_rank_hint),
                                          "source_ref": "skill:directory"})
                _skill_resolved = best if hit else ""
                blocks.append({"kind": "skill", "injected": hit,
                               "chars": _skill_chars if hit else 0,
                               "relevance": best_score,
                               "name": best or "", "names": list(_injected_names),
                               "hint": str(skill_hint or ""),
                               "hint_used": hint_used, "tier": tier_of_best or "",
                               "rank_hint": list(_rank_names),
                               "reason":
                                   (f"候选管线指定技能 {best}（外部规划器选择，绕过关键词阈值）"
                                    if (hit and hint_used and len(_injected_names) <= 1)
                                    else (f"多技能注入 {len(_injected_names)} 个："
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
                                                f"{len(_rank_names)} 个可 read_skill 的技能")))))})
            except Exception as e:
                logger.debug("[prefetch] 技能匹配失败（fail-open）: %s", e)
                blocks.append({"kind": "skill", "injected": False, "chars": 0,
                               "reason": f"匹配异常（fail-open）: {e}"})
        # rag block(单一入三出,已外置 _rag_block;预选前构造复用)
        _rag = _pp_kinds.get("rag") or {}
        if _rag.get("text"):
            parts.append("[PLANNER_ONLY]\n" + _rag["text"])
        if _rag.get("block"):
            blocks.append(_rag["block"])
        if _rag.get("cap"):
            capture_items.append(_rag["cap"])
        # case block(few-shot 金例,已外置 _case_block;预选前构造复用)
        _case = _pp_kinds.get("case") or {}
        if _case.get("text"):
            parts.append("[PLANNER_ONLY]\n" + _case["text"])
        if _case.get("block"):
            blocks.append(_case["block"])
        if _case.get("cap"):
            capture_items.append(_case["cap"])
        report = {
            "blocks": blocks,
            "injected_kinds": [b["kind"] for b in blocks if b.get("injected")],
            "dropped_kinds": [b["kind"] for b in blocks if not b.get("injected")],
            "chars_total": sum(len(p) for p in parts),
            "elapsed_ms": round((_time.perf_counter() - _t0) * 1000, 2),
            "skill_force_tools": list(dict.fromkeys(force_tools)),
            "skill_resolved": _skill_resolved,
            "capture_items": [
                {**{k: v for k, v in c.items() if k != "text"},
                 "text": _mask_excerpt(c.get("text") or ""),
                 "content_sha": _capture_sha(c.get("text") or "")}
                for c in capture_items
            ],
        }
        if not parts:
            return _user_q, report
        return "\n\n".join(parts) + f"\n\n[用户问题]\n{_user_q}", report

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
        lk = self._session_lock(session_id)
        # H1：加超时，防"孤儿 run"永久持锁把同会话后续 run 挂死（白占一个 worker）。
        # 孤儿 run 自身由 step 探针读本 run 停止位协作自停；此处兜住"锁永不释放"的极端。
        try:
            _lock_to = _safe_env_float("QD_SESSION_LOCK_TIMEOUT", 600)
        except Exception:
            _lock_to = 600.0
        if _lock_to > 0:
            _got_lock = lk.acquire(timeout=_lock_to)
        else:
            lk.acquire()
            _got_lock = True
        if not _got_lock:
            logger.warning("[session] 会话锁等待超时 %ss，拒绝本轮：%s", _lock_to, session_id)
            try:
                unregister_run_hooks(session_id)
            except Exception:
                pass
            try:
                from .message_queue import clear_stop_run
                clear_stop_run(_run_id)
            except Exception as e:
                logger.warning("[session] 清理停止标记失败: %s: %s",
                               type(e).__name__, e)
            return ("[会话繁忙] 该会话上一个任务仍在执行（可能已卡死）；本次未执行。"
                    "请稍后重试，或先发送停止指令。")
        agent = None                 # 供 finally 清 `_plan_prerun`（防跨 run 残留）
        # P4-3b（2026-12-14）：service 路径（chat() 直调/测试/脚本）补中断探针——
        # 原仅 message_queue worker 路径注册 step_checks，service 路径 request_stop_run
        # 置位后无人查（实跑探针实测：chat() 跑完全程不停）。与 worker 路径同款注册，
        # 两条入口中断机制对称。
        try:
            from .qd_hooks import _UserInterruptError
            from .message_queue import is_stop_requested_run

            def _service_cancel_check(_step_data=None):
                from .qd_hooks import current_run_id
                _rid = str(current_run_id() or "")
                if _rid and is_stop_requested_run(_rid):
                    raise _UserInterruptError("user interrupted")
        except Exception:
            _service_cancel_check = None
        try:
            if (_service_cancel_check is not None
                    and not _hooks_now().get("step_checks")):
                register_run_hooks(session_id, step_checks=[_service_cancel_check])
        except Exception:
            pass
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
            except Exception:
                pass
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
            except Exception:
                pass
            try:
                agent.skills = self.skills
            except Exception:
                pass
            # [PLANNER_ONLY] 构造：**先于 run 前预跑**
            # 规划器上下文（resolve/memory/RAG 块）在 prefetch 之前构造；
            # 原实现从 prefetch 的 task 里抽上下文给规划器 ⇒ 时序错位，属性读到空/上轮残留。
            # 这里独立构造一次，既挂给宿主，又传给 prefetch 复用（避免 memory/rag 二次检索）。
            _planner_prebuilt = _planner_only_blocks(
                message, resolve_info, session_id,
                retriever=getattr(self, "retriever", None),
                memory=getattr(self, "memory", None))
            _planner_ctx = _planner_context_text(_planner_prebuilt[0])
            # ★ 规划器 system 只喂「域纪律 + 动态上下文」，**不再拼 qd_system 原文**。
            #   qd_system.txt 是执行器 system（含 {{ tool_availability }} 等未渲染
            #   Jinja 槽 + "plan 是唯一执行依据 / 重活分发走 runner" 等执行器行为指令）：
            #   原文拼进规划器 system 会 ①{{ }} 槽泄漏、②把执行器口径污染给规划器
            #   ⇒ 规划器照执行器口径展开流水线（双管线根因）。规划器自身纪律由
            #   PLAN_SYSTEM（task_plan.yaml）完整提供，无需再接执行器基座。
            agent._planner_context = _planner_ctx
            # ★★ skill 进预选：**预选先于 prefetch**。
            #    预选这一次 LLM 调用同时产出「技能 + 工具」；技能要当强提示传进
            #    _prefetch 覆盖 _rank_skills 的关键词 top-1 ⇒ 必须早于它。
            #    reset+预选整体前移（`_run_inner` 经 `_plan_prerun_done()`
            #    跳过重跑——它内部的 reset 会清掉预选刚激活的工具）。
            #    fail-open：任一步抛异常 ⇒ flag 不置位 ⇒ _run_inner 走原路径
            #    （reset+预选照常，只是没有技能提示）⇒ 与改造前一致。
            skill_hint = ""
            _run_message = message
            try:
                _pre = agent.plan_prerun(message) or {}
                skill_hint = str(_pre.get("skill") or "")
                # 短追问（继续/接着…）已被 plan_prerun 内联上一轮目标：
                # 进 agent 的任务用内联文本，模型才知道"继续什么"。
                _run_message = str(_pre.get("run_message") or message)
            except Exception as e:
                _warn_once("preselect",
                           "[preselect] run 前预选失败（fail-open，转 _run_inner 原路径）"
                           ": %s: %s", type(e).__name__, e)
            # ★ 阶段4（影子）：技能选择事件链（fail-soft，不换排序）。
            #   候选快照 = 预选 report 的 skill_catalog.candidates（eligible 全集 +
            #   分数 + 曝光标记，漏斗 eligible_but_not_exposed 的判据源）；选中技能
            #   版本在**选择时刻冻结**（registry active_version），后续文件变更
            #   不改写历史事件（§6.2）。注入/执行状态由 prefetch 与收尾回填。
            agent._skill_event_id = None
            try:
                import uuid as _uuid
                from .skill_state import skill_events as _se
                from .skill_state import skill_registry as _sr
                _sk_rep = getattr(agent, "last_plan_report", None) or {}
                _sk_cat = _sk_rep.get("skill_catalog") or {}
                _sel = str(_sk_rep.get("skill") or "")
                _sel_ver = ""
                if _sel:
                    _sel_id = _sr.resolve_skill_id(getattr(agent, "skills", None), _sel)
                    _sel_ver = _sr.get_active_version(_sel_id) or ""
                agent._skill_event_id = _se.record_selection(
                    request_id=_uuid.uuid4().hex,
                    session_id=session_id,
                    query=message,
                    candidates=_sk_cat.get("candidates") or [],
                    selected_skill_id=_sel, selected_version=_sel_ver)
            except Exception as e:
                logger.debug("[skill-events] 选择事件记录跳过(fail-open): %s: %s",
                             type(e).__name__, e)
            # F（2026-12-07）：plan 判无（skill=""）⇒ 本轮 prefetch 降级 rank-only，不再因
            #   BM25/关键词近似自动注入技能卡片；否则「模式G 动态 skill」与「近似技能卡片」
            #   双技能并存、架空 plan 的"唯一技能选择器"地位。
            # P1-5（2026-12-13）：plan 状态位从 service self（跨会话共享）挪到
            # **session 键控字典**——两会话并发跑 plan=G/S 混合时，此前 self._qd_plan_g
            # 互相污染（会话 B 的 G 覆盖会话 A 的 S 门）。session_id 在场 ⇒ 按会话隔离。
            self._qd_plan_flags = getattr(self, "_qd_plan_flags", None) or {}
            _lp_rep = getattr(agent, "last_plan_report", None) or {}
            self._qd_plan_flags[session_id] = {
                "g": not str((_lp_rep or {}).get("skill") or "").strip(),
                "f": (str(_lp_rep.get("plan_mode") or "").strip() == "F"),
            }
            _pf = self._qd_plan_flags[session_id]
            # 边①（模式F 三态）：G 不注 / F 注参考卡 / S 注选中（skill_hint 已覆盖 S）。
            _forge_refs = ([str(x) for x in (_lp_rep.get("reference_skills") or []) if str(x).strip()]
                           if _pf["f"] else [])
            task, prefetch_report = self._prefetch(_run_message, session_id, resolve_info,
                                                   skill_hint=skill_hint,
                                                   forge_refs=_forge_refs,
                                                   planner_prebuilt=_planner_prebuilt)
            # [PLANNER_ONLY] 从主 agent 任务里剥离
            # 只给规划器看，主 agent 照规划干即可。用构造阶段记录的正文明细
            # **精确删除**，不用正则猜块边界：旧正则的 lookahead 只认
            # [PLANNER_ONLY]/[用户问题]，遇到"记忆块→技能卡片→RAG 块"顺序会把
            # 技能卡片连同 run_skill 提示、编排块一起误删，执行器因此不会派活。
            for _pv in _planner_prebuilt[1].values():
                _seg = _pv.get("text") or ""
                if _seg:
                    task = task.replace("[PLANNER_ONLY]\n" + _seg, "")
            task = re.sub(r'\n{3,}', '\n\n', task).strip()
            # ★ 阶段4（续）：实际注入的技能（可能是关键词回落 top-1，非 planner
            #   点名）标记到事件——选中与注入是两个状态（§6.2 漏斗第③段）。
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
            # ★ 技能卡片 ↔ 工具激活解耦：prefetch 注入执行型技能时卡片
            #   点名 run_skill，它却是按需工具 ⇒ 交给 agent 在预选后激活（见 qd_agent._run_inner）。
            #   挂在 agent 上（同 last_user_query 范式），run 后由 _run_inner 清空防跨轮残留。
            try:
                agent.prefetch_force_tools = list(
                    prefetch_report.get("skill_force_tools") or [])
                # ★ F1：按**实际注入的技能**补声明工具。
                #   preselect 的技能补位只认 planner 点名的 skill 字段；而此处注入的
                #   `skill_resolved` 可能是关键词回落 top-1（planner 未点名）⇒ 正文
                #   引用的工具不在面里（run10 D1）。复用 agent.supplement_skill_declared
                #   （同源 _merge_skill_declared + build_skill_catalog + 同一上限）。
                _resolved = str(prefetch_report.get("skill_resolved") or "")
                if _resolved:
                    _add = agent.supplement_skill_declared(
                        _resolved, extra_selected=agent.prefetch_force_tools)
                    if _add:
                        agent.prefetch_force_tools = list(
                            agent.prefetch_force_tools) + list(_add)
            except Exception as e:
                logger.debug("[prefetch] 技能声明工具补位失败（fail-open）: %s", e)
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
                lk.release()
            except Exception:
                pass
            # 清一次性标记（skill 进预选）：run 中途异常/用户停止时
            # `_run_inner` 可能根本没跑到消费点 ⇒ 标记残留会让**下一次** run
            # 跳过 reset+预选（上轮激活残留 + 无技能提示），是跨 run 污染源。
            if agent is not None:
                try:
                    agent._plan_prerun = False
                except Exception:
                    pass
            try:
                unregister_run_hooks(session_id)
            except Exception:
                pass
            try:
                from .message_queue import clear_stop_run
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
