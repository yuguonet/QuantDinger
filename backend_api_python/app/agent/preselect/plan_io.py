# -*- coding: utf-8 -*-
"""plan_io.py — 预选提示词 · plan 解析 · 消息装配（2026-11-29 P7 拆分）。

【职责】外置 plan 的两端：出口（`build_preselect_messages` 拼预选 LLM 的
消息，提示词正文在 prompts/tool_preselect.yaml）与入口（`parse_selection` /
`parse_plan`/`parse_skill_field` 容错解析）。变更驱动：提示词调优与解析容错
链各自独立演进，与 lint 规则/目录呈现无关。

⚠ parse_plan 的 `domains` 域名校验吃 DATA_DOMAIN_TOOLS（domain_state 叶子
  导入，无环）。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ..log import logger
from .domain_state import DATA_DOMAIN_TOOLS

__all__ = [
    "PRESELECT_SYSTEM", "PRESELECT_PROMPT",
    "build_preselect_messages", "parse_selection", "parse_plan", "parse_skill_field",
]


# ═══════════════════════════════════════════════════════════════════════════
#  五、提示词 —— 外置 plan（对齐 plan_system.txt 的"工具面 = 任务书副产品"）
#  2026-10-14 外置到 prompts/tool_preselect.yaml（system + user 两段，勿再写回常量）
# ═══════════════════════════════════════════════════════════════════════════
from ..prompts import load_prompt_doc as _load_prompt_doc

_preselect_prompts = _load_prompt_doc("tool_preselect")
PRESELECT_SYSTEM = _preselect_prompts["system"]
PRESELECT_PROMPT = _preselect_prompts["user"]

#: §14.4 固定模板骨架 = system + user 模板空槽（query/already/catalog/history/
#: skills/max_tools 全空）的字符数。`preselect_catalog_chars` 用它补足"预选
#: 那一轮输入"里与目录无关的固定部分；口径单一可复现（同模板同值）。
_PRESELECT_FIXED_CHARS = len(PRESELECT_SYSTEM) + len(PRESELECT_PROMPT.format(
    query="", already="", catalog="", max_tools=0, history="", skills=""))

def parse_skill_field(parsed, body: str, valid_skills: Sequence[str]) -> str:
    """从 plan JSON 里取技能名（2026-10-17 skill 进预选）。

    与 `parse_selection` 同三条哲学：
      ① 名字必须**逐字来自目录**（valid_skills），编造 ⇒ 丢弃 + debug 留痕；
      ② **显式优先**：给了 skill 字段（含 null）就不再扫正文——模型明说"没有
         匹配"时，不得从它自己写的 goal 里捞名字硬塞（对照 test_v9 的
         `test_parse_respects_explicit_empty_tools`）；
      ③ 字段**整体缺失**才回退正文逐字扫描（模型把技能名写进了 goal 却漏了
         字段 ⇒ 白丢一次召回，这是容错链，不是兜底补丁）。

    Returns:
        技能显示名；无需/不可用/幻觉 一律 "" ⇒ 调用方回落 `_rank_skills`。
    """
    valid = {str(s).strip() for s in (valid_skills or ()) if str(s).strip()}
    if not valid:
        return ""
    if isinstance(parsed, dict) and "skill" in parsed:
        v = parsed.get("skill")
        raw = v.strip() if isinstance(v, str) else ""
        if raw and raw in valid:
            return raw
        if raw:
            logger.debug("[preselect] 技能名 %r 不在目录（幻觉？）⇒ 丢弃，回落关键词选择", raw)
        return ""
    for s in sorted(valid, key=len, reverse=True):
        if re.search(r"(?<![A-Za-z0-9_-])" + re.escape(s) + r"(?![A-Za-z0-9_-])", body or ""):
            return s
    return ""


def build_preselect_messages(
    query: str,
    catalog: str,
    max_tools: int,
    already: Optional[Sequence[str]] = None,
    history_hint: str = "",
    coding_hint: str = "",
    skills: str = "",
) -> list:
    """构造预选请求（无 tools，纯文本回合）。

    Args:
        already: 已常驻（必注入层）工具名。**必须传**：不告诉模型"web_search 已经
            有了"，它遇到"今天天气"这种需要联网、但目录里全是金融工具的任务时，
            就会从目录里硬凑无关工具（首版实测如此）。
        history_hint: 历史表现提示（2026-10-01 闭环消费端）。来自
            `chain/weight_hints.hint_text()`——低权重工具/链路 + 领域命中率。
            **只提示不过滤**：低权重不等于这次不需要，硬过滤会让模型在真需要时
            拿不到工具。空串时该段不出现（不占位、不打扰）。
        coding_hint: 【T6·2026-10-16】编码类工具自 T2 起进入延迟层，目录里有了但
            模型未必认得出用途 ⇒ 给一句"需要读写文件/跑脚本/调试代码时优先选这些"。
            同样**只提示不过滤**，空串时不出现（不改 system、不占 token）。
            ★ 2026-10-21 用户裁定（方案 A）：**参数与拼装能力保留**（设计文档
            §3.3 第 5 步把 coding_hint 登记为 plan 契约，删它=破坏契约+降智），
            但**生产调用方（qd_preselect）已不再传值** ⇒ 预选这一轮不再注入。
            撤回理由（实测 tmp/seq1_payload_dump.txt 第 59-60 行 + 
            tmp/probe_coding_hint_impact2_20261021.py 复刻真实裁剪链路）：
              ① 判据是"全网合法点名集"⇒ cli 模式**每轮必注入**，纯股票任务纯属
                 无关 token；
              ② 它作为**末段**追加在模板最后一行「用户"{query}" →」之后 ⇒ 把
                 续写引导顶断，模型看到的是半句示例 + 无关提示。
            能力损失（已核对，不阻断）：编码类任务目录**本来就含**全部编码工具
            （纯编码 query 实测目录 48 条含 7 个编码工具）⇒ 模型照常点名；
            目录被裁掉编码工具的混合任务，主循环系统提示的"延迟层清单"仍列着
            这些名字，模型可自行 activate_tools 补回。
            回滚方式：qd_preselect 调用处补回 `coding_hint=...` 一行即可。
        skills: 【2026-10-17 skill 进预选】技能目录段（build_skill_catalog 产出），
            排在**工具目录之前**（方法论优先于工具）。空串时模板该行与改造前
            逐字一致 ⇒ 关停路径零痕迹；非空时由调用方保证带尾换行（段后自然
            换行接工具目录标题）。技能契约字段（"skill"）的说明写在段内，
            与段同生共死——关停时不留下"要求输出一个不存在的字段"的死指令。
    """
    already_txt = ", ".join(already) if already else "（无）"
    hist_txt = ("\n历史表现（仅供参考，不是禁令）：\n" + history_hint
                if history_hint else "")
    # 【T6·2026-10-16 最终形态】编码线索**完全在 Python 侧追加**：
    # 模板（PRESELECT_PROMPT）是 v9 逐字对拍契约 ⇒ 不放条件占位（空串会多一个空行）。
    # 空 hint 时**零痕迹**，非空时作为末段追加。
    # ⚠ 末段追加会顶断模板末行「用户"{query}" →」的续写引导（2026-10-21 实测）；
    #   故当前**无生产调用方传值**（见上 coding_hint 说明）。若将来要重新启用，
    #   应改插在「【示例】」之前（工具目录之后），而不是追加在末尾。
    body = PRESELECT_PROMPT.format(
        query=(query or "")[:800], already=already_txt,
        catalog=catalog, max_tools=max_tools, history=hist_txt,
        skills=skills or "")
    if coding_hint:
        body = body + "\n" + coding_hint
    return [
        {"role": "system", "content": PRESELECT_SYSTEM},
        {"role": "user", "content": body},
    ]


# ═══════════════════════════════════════════════════════════════════════════
#  六、结果解析
# ═══════════════════════════════════════════════════════════════════════════
_JSON_ARRAY_RE = re.compile(r"\[[^\]]*\]", re.S)
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.S)


def _strip_fence(text: str) -> str:
    body = (text or "").strip()
    return re.sub(r"^```(?:json)?|```$", "", body, flags=re.M).strip()


def parse_selection(text: str, valid_names: Sequence[str], max_tools: int) -> List[str]:
    """从 LLM 返回文本里解析工具名列表（兼容裸数组与 plan JSON 两种输出）。

    容错链：整体 JSON → 提取首个 `[...]`/`{...}` → 目录逐字扫描兜底。
    **一律对照 valid_names 过滤**（模型幻觉出的名字直接丢弃）。
    """
    valid = set(valid_names)
    raw_items: List[Any] = []
    body = _strip_fence(text)

    parsed = None
    try:
        parsed = json.loads(body)
    except Exception:
        for pat in (_JSON_OBJECT_RE, _JSON_ARRAY_RE):
            m = pat.search(body)
            if m:
                try:
                    parsed = json.loads(m.group(0))
                    break
                except Exception:
                    parsed = None

    found_list = False
    if isinstance(parsed, list):
        raw_items = parsed
        found_list = True
    elif isinstance(parsed, dict):
        for key in ("tools", "selected", "names", "result"):
            if isinstance(parsed.get(key), list):
                raw_items = parsed[key]
                found_list = True
                break
    if not raw_items and not found_list:
        # ★ 2026-10-13 P9 补齐容错链最后一环：结构化 JSON 里**根本没有**工具字段
        #   （模型把工具名写进了 goal/deliverables 正文）时，旧实现直接返回空
        #   ⇒ 与 docstring 声明的"目录逐字扫描兜底"不符，白丢一次召回。
        #   反之，模型**显式**给了空列表（`"tools": []`）时必须尊重：那是
        #   "这任务不用工具"的判断，从正文捞名字硬塞就是自作主张（宁可不补）。
        # ★ 2026-10-14 G6：原为裸子串 `n in body` ⇒ 前缀名会误捞：正文只提
        #   `get_fund_flow_daily` 时，`get_fund_flow`（它的前缀且在目录里）一起被捞进。
        #   噪声被推给下游 lint。改成标识符词边界匹配（`(?<![\w])n(?![\w])`）。
        raw_items = [n for n in valid_names if n and re.search(
            r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(n), body)]

    out: List[str] = []
    seen: Set[str] = set()
    for item in raw_items:
        name = item if isinstance(item, str) else str((item or {}).get("name", ""))
        name = name.strip().strip("\"'")
        if not name or name in seen or name not in valid:
            continue                     # ★ 幻觉名/已下线工具：丢弃
        seen.add(name)
        out.append(name)
        if len(out) >= max_tools:
            break
    return out


def parse_plan(text: str, valid_names: Sequence[str], max_tools: int,
               *, valid_skills: Sequence[str] = ()) -> dict:
    """解析外置 plan → {"goal", "deliverables", "domains", "tools"[, "skill"]}。

    与 `parse_selection` 的区别：本函数**保留 goal/deliverables**，因为 lint 的
    R1 覆盖检查要看"交付承诺了什么信息"（判据来源）。退化路径（模型只回了裸数组）
    仍然可用：此时 goal/deliverables 为空，linter 改用**用户问题**做域识别。

    ★ `valid_skills`（2026-10-17 skill 进预选）：**关键字参数且默认空**——
    不传时返回字典**不含 "skill" 键**，与 v9 基线逐键对拍的调用形态一字不差
    （tests/_p9_preselect_baseline 用 `parse_plan(v, NAMES, 5)` 三参调用）。
    传了才解析技能名，语义见 `parse_skill_field`。
    """
    body = _strip_fence(text)
    parsed = None
    try:
        parsed = json.loads(body)
    except Exception:
        m = _JSON_OBJECT_RE.search(body)
        if m:
            try:
                parsed = json.loads(m.group(0))
            except Exception:
                parsed = None

    goal, deliverables = "", []
    domains: List[str] = []
    if isinstance(parsed, dict):
        goal = str(parsed.get("goal") or parsed.get("task") or "")[:600]
        dv = parsed.get("deliverables")
        if isinstance(dv, (list, tuple)):
            deliverables = [str(x)[:200] for x in dv if str(x).strip()][:12]
        elif isinstance(dv, str) and dv.strip():
            deliverables = [dv.strip()[:200]]
        # P5（2026-11-28）：LLM 声明域——域名校验（幻觉域名一律丢弃），
        # 与工具名幻觉过滤同构（方案 §3.2 通道一）。
        doms = parsed.get("domains")
        if isinstance(doms, (list, tuple)):
            _valid_doms = set(DATA_DOMAIN_TOOLS)
            domains = [str(d).strip() for d in doms
                       if str(d).strip() in _valid_doms][:16]

    out = {
        "goal": goal,
        "deliverables": deliverables,
        "domains": domains,
        "tools": parse_selection(text, valid_names, max_tools),
        "parsed": isinstance(parsed, dict),
    }
    if valid_skills:
        out["skill"] = parse_skill_field(parsed, body, valid_skills)
    return out

