# -*- coding: utf-8 -*-
"""plan_io.py — 规划调用 I/O · plan 解析 · 消息装配（2026-11-29 P7 拆分）。

【职责】外置 plan 的两端：出口（`build_plan_messages` 拼规划 LLM 的
消息，提示词正文在 prompts/task_plan.yaml，旧名 tool_preselect.yaml 同内容
保兼容）与入口（`parse_tool_names` / `parse_plan`/`parse_skill_field` 容错
解析）。变更驱动：提示词调优与解析容错链各自独立演进，与 lint 规则/目录
呈现无关。

【2026-12-05 rename-first（用户裁定）】那次 LLM 调用主体是**规划**
（goal/deliverables/phases），工具选择是副产品 ⇒ 名字从「预选」归位为
「规划」；steps 结构命名为 **phases（分阶段执行合同）**——编排器
（运行时消费层，LangGraph 同位置）未建前，合同名不冒「编排」之名。
本文件已叫 plan_io，语义先行归位，不再改名。

⚠ parse_plan 的 `domains` 域名校验吃 DATA_DOMAIN_TOOLS（domain_state 叶子
  导入，无环）。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ..log import logger
from .domain_state import DATA_DOMAIN_TOOLS, DOMAIN_LABELS

__all__ = [
    "PLAN_SYSTEM", "PLAN_PROMPT",
    "build_plan_messages", "parse_tool_names", "parse_plan", "parse_skill_field",
]


#  五、提示词 —— 外置 plan（对齐 plan_system.txt 的"工具面 = 任务书副产品"）
#   外置到 prompts/tool_preselect.yaml（system + user 两段，勿再写回常量）
from ..prompts import load_prompt_doc as _load_prompt_doc

_preselect_prompts = _load_prompt_doc("task_plan")   #  rename-first：tool_preselect.yaml → task_plan.yaml（内容同源拷贝）
PLAN_SYSTEM = _preselect_prompts["system"]
PLAN_PROMPT = _preselect_prompts["user"]

#§14.4 固定模板骨架 = system + user 模板空槽（query/already/catalog/history/
#skills/max_tools 全空）的字符数。`plan_catalog_chars` 用它补足"预选
#那一轮输入"里与目录无关的固定部分；口径单一可复现（同模板同值）。
_PLAN_FIXED_CHARS = len(PLAN_SYSTEM) + len(PLAN_PROMPT.format(
    query="", already="", catalog="", max_tools=0, history="", skills=""))

def _plan_domain_names() -> List[str]:
    """可选任务域 = 已装配域卡片（拔插事实源）；卡片为空时回退工具域表。

    只认"有卡片的域"，不把 `knowledge/sysctl` 这类工具分组当任务域推给模型。
    """
    try:
        from ..domain_profiles import registered_domains
        names = list(registered_domains())
    except Exception:  # noqa: BLE001 —— 注册表不可用按域表回退（fail-open）
        names = []
    return names or sorted(DATA_DOMAIN_TOOLS)


def _domain_values_line() -> str:
    """可用领域值（强制枚举；唯一来源 = 域卡片注册表）。

    用户口径（2026-12-19）：**提示词强制从枚举里选**，不做 `software→code`
    这类同义归一——归一会把"模型没按要求输出"藏起来。可多选，逗号分隔；
    无专属域填 chat（等价于不声明）。
    """
    try:
        names = _plan_domain_names()
    except Exception:  # noqa: BLE001 —— 提示词增强失败不得阻断规划
        return ""
    if not names:
        return ""
    items = " | ".join(f"{n}（{DOMAIN_LABELS.get(n) or n}）" for n in names)
    return ("【领域取值】「领域」只能填：chat（通用/无专属域） | " + items
            + "；可多选，用「,」分隔（如 code, finance）。不得自造域名。")


def parse_skill_field(parsed, body: str, valid_skills: Sequence[str]) -> str:
    """从 plan JSON 里取技能名（2026-10-17 skill 进预选）。

    与 `parse_tool_names` 同三条哲学：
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


def build_plan_messages(
    query: str,
    catalog: str,
    max_tools: int,
    already: Optional[Sequence[str]] = None,
    history_hint: str = "",
    coding_hint: str = "",
    skills: str = "",
    planner_context: str = "",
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
            但**生产调用方（qd_plan）已不再传值** ⇒ 预选这一轮不再注入。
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
            回滚方式：qd_plan 调用处补回 `coding_hint=...` 一行即可。
        skills: 【2026-10-17 skill 进预选】技能目录段（build_skill_catalog 产出），
            排在**工具目录之前**（方法论优先于工具）。空串时模板该行与改造前
            逐字一致 ⇒ 关停路径零痕迹；非空时由调用方保证带尾换行（段后自然
            换行接工具目录标题）。技能契约字段（"skill"）的说明写在段内，
            与段同生共死——关停时不留下"要求输出一个不存在的字段"的死指令。
        planner_context: 规划器专属上下文（域纪律 + 动态上下文；**不含执行器
            qd_system**，避免基座污染）。作为**独立 system 消息**注入一次，不进 user 模板：
            user 模板的 `{query}` 占位符出现两次，若把上下文拼进 query 会被
            注入两遍，且受 query 的 800 字符截断切成半句。空串时 system 与
            改造前逐字一致 ⇒ 基线对拍零登记。
    """
    already_txt = ", ".join(already) if already else "（无）"
    hist_txt = ("\n历史表现（仅供参考，不是禁令）：\n" + history_hint
                if history_hint else "")
    # （T6·最终形态）编码线索**完全在 Python 侧追加**：
    # 模板（PLAN_PROMPT）是  逐字对拍契约 ⇒ 不放条件占位（空串会多一个空行）。
    # 空 hint 时**零痕迹**，非空时作为末段追加。
    # ⚠ 末段追加会顶断模板末行「用户"{query}" →」的续写引导；
    #   故当前**无生产调用方传值**（见上 coding_hint 说明）。若将来要重新启用，
    #   应改插在「【示例】」之前（工具目录之后），而不是追加在末尾。
    body = PLAN_PROMPT.format(
        query=(query or "")[:800], already=already_txt,
        catalog=catalog, max_tools=max_tools, history=hist_txt,
        skills=skills or "")
    if coding_hint:
        body = body + "\n" + coding_hint
    system_content = PLAN_SYSTEM
    # 域值自动注册（2026-12-19）：可用域 = 域表（工具目录派生），换域/加卡片
    # 自动出现在提示词里。此前只有示例里的 finance，模型对 code 任务写
    # `领域：software` ⇒ parse_plan 丢弃 ⇒ 工具面跑空（实测事故链）。
    _dom_line = _domain_values_line()
    if _dom_line:
        system_content = system_content + "\n\n" + _dom_line
    if planner_context:
        system_content = system_content + "\n\n" + planner_context
    return [
        {"role": "system", "content": system_content},
        {"role": "user", "content": body},
    ]


#  六、结果解析
_JSON_ARRAY_RE = re.compile(r"\[[^\]]*\]", re.S)
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.S)


def _strip_fence(text: str) -> str:
    body = (text or "").strip()
    return re.sub(r"^```(?:json)?|```$", "", body, flags=re.M).strip()


def parse_tool_names(text: str, valid_names: Sequence[str], max_tools: int) -> List[str]:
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
        # ★   补齐容错链最后一环：结构化 JSON 里**根本没有**工具字段
        #   （模型把工具名写进了 goal/deliverables 正文）时，旧实现直接返回空
        #   ⇒ 与 docstring 声明的"目录逐字扫描兜底"不符，白丢一次召回。
        #   反之，模型**显式**给了空列表（`"tools": []`）时必须尊重：那是
        #   "这任务不用工具"的判断，从正文捞名字硬塞就是自作主张（宁可不补）。
        # ★  G6：原为裸子串 `n in body` ⇒ 前缀名会误捞：正文只提
        #   `get_fund_flow_daily` 时，`get_fund_flow`（它的前缀且在目录里）一起被捞进。
        #   噪声被推给下游 lint。改成标识符词边界匹配（`(?<![\w])n(?![\w])`）。
        raw_items = [n for n in valid_names if n and re.search(
            r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(n), body)]

    out: List[str] = []
    seen: Set[str] = set()
    for item in raw_items:
        # P1-8（2026-12-14）：异形 item 容错——isinstance 非 str 的 dict/int/None 是
        # LLM 解析畸形；原 `str((item or {}).get("name", ""))` 在 item 为 int 时
        # AttributeError（int 无 .get）⇒ 全函数崩。显式 dict 走 .get，其余转 str。
        if isinstance(item, dict):
            name = str(item.get("name", "") or "")
        elif isinstance(item, str):
            name = item
        else:
            name = str(item or "")
        name = name.strip().strip("\"'")
        if not name or name in seen or name not in valid:
            logger.debug("[plan_io] parse_tool_names 丢弃: %r (seen=%s valid=%s)",
                        name, name in seen, name not in valid)
            continue                     # ★ 幻觉名/已下线工具：丢弃
        seen.add(name)
        out.append(name)
        if len(out) >= max_tools:
            break
    return out


def parse_plan(text: str, valid_names: Sequence[str], max_tools: int,
                *, valid_skills: Sequence[str] = ()) -> dict:
    """解析外置 plan（skill 级规划文本）→ {"goal", "deliverables", "domains",
    "tools"[, "skill"], "plan_text"}。

    2026-12-06：plan 层产出 skill 级规划文本（去 JSON 骨架）。从文本提取：
    - tools：反引号包裹的 `工具名` 比对白名单
    - deliverables：从"交付要求"/"使用场景"段提取
    - domains/skill：从"## 规划元信息"段提取
    - plan_text：去除事实底稿后的正文（供 qd_agent 注入执行器）
    """
    body = _strip_fence(text)
    valid = set(valid_names or ())
    _valid_doms = set(_plan_domain_names())

    # 工具名提取：优先「## 工具清单」段（纯名列），回退旧版调用语句（取括号前）。
    # 工具清单是机器提取的可靠来源；旧版调用语句仅作兼容回退，新 G 模式只产高层阶段。
    tools = []
    _seen = set()
    _sec = re.search(r'##\s*工具清单\s*\n(.+?)(?:\n##|\Z)', body, re.S)
    if _sec:
        for line in _sec.group(1).splitlines():
            _m = re.match(r'`([^`]+)`', line.strip())
            if _m:
                _name = _m.group(1).strip()
                if _name in valid and _name not in _seen:
                    tools.append(_name)
                    _seen.add(_name)
    # 回退：从调用语句提取（取第一个左括号前的纯工具名）
    if not tools:
        _tool_re = re.compile(r'`([^`]+)`')
        for m in _tool_re.finditer(body):
            _raw = m.group(1).strip()
            name = _raw.split("(", 1)[0].strip()
            if name in valid and name not in _seen:
                tools.append(name)
                _seen.add(name)
    tools = tools[:max_tools]
    # 回退②（JSON 输出容错）：模型无视 markdown 模板、直接回裸数组或 plan JSON
    #   （旧契约）时，上面的反引号扫描捞不到名字 ⇒ 白丢一次召回。只在 body
    #   **形如 JSON** 时交给 `parse_tool_names`（整体 JSON → 首个 [...]/{...} →
    #   注册表校验），名字仍对照白名单过滤；markdown 正文保持严格反引号口径，
    #   不在散文里乱捞（防"不要用 get_kline"这类否定句被当真）。
    if not tools and body.lstrip()[:1] in ("[", "{"):
        tools = parse_tool_names(body, valid_names, max_tools)[:max_tools]

    # deliverables：优先取「## 交付物」段下 `- bullet` 逐行（双模式新模板格式）；
    #   回退旧「交付物：①②同句」；再回退「适用：」。缺此 bullet 分支 → 新模式
    #   交付物恒空 → _qd_task_spec.deliverables 空 → 覆盖核对整段静默跳过。
    deliverables = []
    _dsec = re.search(r'##\s*交付物\s*\n(.+?)(?:\n##|\Z)', body, re.S)
    if _dsec:
        for line in _dsec.group(1).splitlines():
            s = line.strip()
            if s[:1] in ("-", "*", "•", "·"):
                d = s[1:].strip()
                if d and not d.startswith("#"):
                    deliverables.append(d[:200])
        deliverables = deliverables[:12]
    if not deliverables:
        for _key in ("交付要求", "交付物"):
            _m = re.search(rf'{_key}[：:]\s*(.+?)(?:\n|$)', body)
            if _m:
                deliverables = [d.strip() for d in re.split(r'[①②③④⑤⑥⑦⑧⑨⑩]', _m.group(1))
                               if d.strip()][:12]
                break
    if not deliverables:
        # 从"## 使用场景"段提取适用边界后的交付物关键词
        _m = re.search(r'适用[：:]\s*(.+?)(?:\n|$)', body)
        if _m:
            deliverables = [_m.group(1).strip()[:200]][:1]

    # domains/skill/task_mode：从"## 规划元信息"段提取
    domains = []
    invalid_domains: List[str] = []   # 违反枚举的原始 token（显性观测，不做同义归一）
    skill = ""
    task_mode = "数据"   # 默认数据（安全默认：保留既有执行面；方法论由规划器显式声明）
    # P1-2（2026-12-13）：容错 `## 标题[:：]?[\\s\\n]*`——单行示例（`## 规划元信息：领域=X`）
    # 与多行模板都能命中（此前严格 \\n 要求，单行仿写示例 ⇒ 段不捕获、domains/task_mode 全丢）。
    _meta = re.search(r'##\s*规划元信息\s*[:：]?\s*\n?(.+?)(?:\n##|\Z)', body, re.S)
    if _meta:
        _meta_text = _meta.group(1)
        # 任务类型（2026-12-10 架构修复）：方法论问题（"如何评判/怎么分析"类）
        # ⇒ 规划器输出 任务类型：方法论 ⇒ 执行器走轻路径（无取证、交付核对
        # 豁免回炉）；漏声明 ⇒ 默认数据，行为与修复前一致（安全默认）。
        _tm = re.search(r'任务类型[：:]\s*\**\s*(方法论|数据)\s*\**', _meta_text)
        if _tm:
            task_mode = _tm.group(1)
        _dm = re.search(r'领域\s*[：:=]\s*([^\n]*)', _meta_text)
        if _dm:
            # 强制枚举 + 可多选：只收注册域；chat/空/无 = 不声明域。
            # 不做同义归一（software→code 会掩盖模型没按枚举输出的事实）。
            _doms: List[str] = []
            for _tok in re.split(r"[,，、/|]\s*", _dm.group(1)):
                _m = re.match(r"[A-Za-z0-9_\-]+", _tok.strip().strip("`*_ "))
                if not _m:
                    continue
                _d = _m.group(0).lower()
                if _d in ("chat", "general", "none", "无", "空"):
                    continue
                if _d in _valid_doms:
                    if _d not in _doms:
                        _doms.append(_d)
                elif _d not in invalid_domains:
                    invalid_domains.append(_d)
            domains = _doms
        _sm = re.search(r'引用技能[：:]\s*([A-Za-z0-9_-]+)', _meta_text)   # 只取技能名 token，遇全角/括注等非名符号即停（防「…（与上面一致）」括注污染）
        if _sm:
            skill = _sm.group(1)
        if valid_skills and skill not in valid_skills:
            skill = ""

    # goal：从"## 使用场景"段提取（P0-2/P1-2，2026-12-13：容错单行 `## 使用场景：…`
    #   —— task_plan few-shot 示例即单行冒号式；旧正则强制 \n，模型照抄 ⇒ goal 空 ⇒
    #   parsed=False ⇒ R4 仍死。现同时吃「单行冒号」与「标题独占行+正文」两种写法。）
    goal = ""
    _sc = re.search(r'##\s*使用场景[^\S\n]*[:：]?[^\S\n]*\n?(.+?)(?:\n##|\Z)', body, re.S)
    if _sc:
        goal = _sc.group(1).strip()[:600]

    # 模式 F（锻造）：从「## 参考技能」段取参考技能名——R6 逐名对目录查真，全假→降级（不落 F）。
    #   prompt 未开 F 前，正文无此段 ⇒ reference_skills 恒空、plan_mode 不受影响 ⇒ 完全惰性。
    reference_skills: List[str] = []
    _refsec = re.search(r'##\s*参考技能\s*\n(.+?)(?:\n##|\Z)', body, re.S)
    if _refsec:
        _valid_sk = {str(s).strip() for s in (valid_skills or ()) if str(s).strip()}
        for line in _refsec.group(1).splitlines():
            s = line.strip()
            if s[:1] in ("-", "*", "•", "·"):
                # 只取首个名字 token（遇空格/全角括注/括号即停），再逐名对目录查真（防幻觉名）
                _m = re.match(r'([A-Za-z0-9_-]+)', s[1:].strip())
                if _m:
                    _nm = _m.group(1)
                    if _nm in _valid_sk and _nm not in reference_skills:
                        reference_skills.append(_nm)
        if not reference_skills:
            # 兜底：参考技能段非 bullet 格式（模型偶尔写成句子）时，按词边界逐名扫描合法技能名
            for _nm in sorted(_valid_sk, key=len, reverse=True):
                if re.search(r'(?<![A-Za-z0-9_-])' + re.escape(_nm) + r'(?![A-Za-z0-9_-])',
                             _refsec.group(1)):
                    reference_skills.append(_nm)
    # 三态判定：真参考技能 → F；否则按单技能 → S / 无 → G。
    #   F 不设「单一选中技能」：skill 置空（避免被当 S 直接注入/补位），参考集交 prefetch/回炉走。
    if reference_skills:
        plan_mode = "F"
        skill = ""
    elif skill:
        plan_mode = "S"
    else:
        plan_mode = "G"

    # G 模式的 facts survey 是规划底稿，不是执行 Skill；只在注入执行器的正文剥离，
    # goal/tools/deliverables 仍从完整 body 解析，避免事实段干扰既有字段契约。
    plan_text = re.sub(
        r"(?ms)^##[ \t]*(?:已知事实|待核事实|待推导(?:结果)?)[ \t]*\r?\n.*?(?=^##[ \t]|\Z)",
        "", body,
    ).strip()
    out = {
        "goal": goal,
        "deliverables": deliverables,
        "domains": domains,
        "tools": tools,
        "plan_text": plan_text,
        # parsed（P0-2，2026-12-13）：语义从"JSON 解析成功"改为"结构解析出可用规划"——
        # goal 非空即 True（goal = R4 零相关裁剪的语义基准；body 恒非空不可用），
        # 下游 lint_selection(parsed=...) 的 R4/R4b/低置信告警链复活（此前恒 False 死代码）。
        "parsed": bool(goal),
        "plan_mode": plan_mode,
        "reference_skills": reference_skills,
        "task_mode": task_mode,    # 方法论|数据（2026-12-10 架构修复：确定性路由字段）
    }
    if valid_skills:
        out["skill"] = skill
    if invalid_domains:
        # 显性化：模型没按枚举输出（如 software）时不静默归一，交给观测/日志
        # 暴露违规率；域按"未声明"处理（fail-open，不猜）。
        out["invalid_domains"] = invalid_domains
    return out

