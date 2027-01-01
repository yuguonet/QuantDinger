# -*- coding: utf-8 -*-
"""Claim LLM 抽取 —— 多标的回答的结构化解析通道。

【为什么单独成文件】
`chain/claims.py` 的文件级契约是「纯函数层：不碰 DB、不调 LLM」。本模块要发一次
LLM 调用，因此不能并入；规则抽取器保留为解析失败时的兜底，能力不删。

【闸门（零成本，先于任何 LLM 调用）】
复用 `claims.intake_gate`（空回答 / 过短 / 域禁用 / 无可验证词）与
`claims.guess_subject`（抽不出标的）。任一不过直接返回 `[]`，一次 LLM 都不发出去
——寒暄、ack、报错、纯陈述在这里被挡掉。

【防幻觉三道校验，任一不过即丢弃该条】
  ① `quote` 去空白后须为原文子串（另做一次剥 markdown 符号的宽松比对）
  ② `code` 须在原文字面出现
  ③ `p` 非空时该条 `quote` 必须含把握标记（「把握XX%」或「P(T+N涨)=」），否则清空 p

【时间基准（exec_date）】
`exec_date` 是**该条回答的生成日**，不是「现在」。它只用于两件事：把「明天/后天/
11月26日」换算成交易日差，以及给无周期线索的判断定到期日。
  · 实时链路——回答当场生成，传 `current_data_day()`
  · 历史回放——传该记录的**保存时间**，不能拿今天顶
  · 无时间词——基准即当前（实时＝当前数据日）；回放时即记录保存日
拿不到可靠基准就不判：`intake.record_decision` 会整条拒绝入库，宁可漏掉，不能错了。

【方向的两类来源（basis）】
  `labeled`  —— 原文有周期依据（自带 T+N，或多档表格单元格由列头决定）
  `inferred` —— 原文用自然周期词表达（短期/中期/中长线…），按词表映射到最近一档
  `default`  —— 原文没给任何周期线索，落域默认档；**不采信模型自行猜测的周期**
自然语言里的方向同样要抽：人类读「中期结构没有坏、短期在走弱」即得到中期多头+短期空头，
正则读不出。但下列三类**不是**方向预测，一律不抽：条件句（若…则…）、纯仓位动作
（仓位不动/分批减仓）、中性表述（震荡/无共振/反弹≠反转）。

【能力边界：只抽 direction 与 level】
幅度（magnitude）不抽。历史 564 条 magnitude 抽样 18 条全为噪音——净占比、当日涨幅、
筹码套牢比例、区间分位、炸板率都被规则误抽成「预测幅度」，每条回评必错。新通道不
复制该缺陷；规则抽取器仍保留该能力，需要时由调用方开关恢复。

【返回语义】
`[]`   —— 闸门判定本就不该抽（不是故障，调用方无需回退）
`None` —— 调用或解析失败（调用方回退规则抽取器）
`list` —— 抽取成功，可能为空

【域拔插化步骤 1（2026-12-09）】领域词表/提示词外置到 `domain_profiles/` 卡片：
  · `_GENERIC_PROMPT`（通用骨架，grep 不到领域词，守卫测试扫描）+ 卡片
    `prompts["extract"]` 段 **append** 拼接（只此一种 merge 语义，不做整体替换）；
  · 多域粒度（设计 §4.1 拍板）：**一次 LLM 调用**，prompt = 骨架 + 所有命中且
    enabled 域的非空 extract 段按执行优先序 append；claim 归属在后置校验阶段
    按词表逐 claim 判（`claims.attribute_one`，成本恒 1 次调用）；
  · 可观测性：trace 记录本次拼接用了哪个域的哪个 prompt 段（决策依据可回看）；
  · 超预算域降级为不跑抽取但 trace 记录（阈值 env `QD_MULTIDOMAIN_EXEC_BUDGET`，
    默认 3；不裁掉归属，只降级执行）。
"""
from __future__ import annotations
from ..paths import AGENT_ROOT, backend_root, metrics_dir

import json
import os
import re
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from ..log import logger

EXTRACTOR_VER = "llm.v3"

_MAX_CLAIMS = 40
_MAX_TOKENS = 3000
_TIMEOUT_S = 90.0

_HZ_IN_QUOTE = re.compile(r"T\s*\+\s*(\d+)", re.I)

# ── 概率标注契约（claims 契约区同源：把握括注 / P(T+N涨)= 标定格式）────────
_PNOTE_ANY = re.compile(r"把握\s*[:：]?\s*\d{1,3}|P\s*\(\s*T\s*\+?\s*\d+\s*涨\s*\)", re.I)
_PNOTE_HEUR = re.compile(r"把握\s*[:：]?\s*\d{1,3}")
_PNOTE_CALIB = re.compile(r"P\s*\(\s*T\s*\+?\s*(\d+)\s*涨\s*\)\s*[=＝]\s*(0?\.\d+|[01](?:\.0+)?)")

# ── 领域词表（已迁卡片）───────────────────────────────────────────────
# 以下均为域卡片消费项（域拔插化步骤 1），框架层不再持有：
#   _HZ_OK        → TimeProfile.horizon_ok（= label_spec.HORIZON_OK 派生）
#   _TERM_HZ      → TimeProfile.term_map；_bucket → TimeProfile.bucket（_time_hooks）
#   _AXIS_BULL/_AXIS_BEAR → direction 段；_LEVEL_KINDS → level 段（key=subject.kind）
#   _COND_RE/_ADVICE_RE → exclude 段；_CODE_ANY → SubjectProfile.code_pattern
#   _PROMPT 域专属段 → prompts["extract"]（通用骨架留在下方 _GENERIC_PROMPT）
# 语言层通用留框架：_REL_DAYS/_ABS_DATE（相对日期词/日期格式，非领域词）。

# 方向极性契约值（claim.predicted.dir 的合法域；契约区，非领域词）
_DIR_OK = ("bullish", "bearish")

# 精确相对日期词 → 自然日偏移（长词在前，否则「大后天」会被「后天」抢匹配）。
# 语言层通用（换域复用），有意留框架，不进卡片。
_REL_DAYS = (("大后天", 3), ("后天", 2), ("明天", 1), ("明日", 1), ("次日", 1),
             ("今天", 0), ("今日", 0), ("当天", 0), ("日内", 0))
_ABS_DATE = re.compile(r"(?:(20\d{2})[-/年])?(\d{1,2})[-/月](\d{1,2})日?")

# ═══════════════════════════════════════════════════════════════
#  prompt 拼接层（守卫扫描范围）：通用骨架 + 卡片 prompts["extract"] append。
#  ★ 骨架内**禁止出现领域语义词**（tests/test_domain_profile_plug.py 扫描钉住）
# ═══════════════════════════════════════════════════════════════
_GENERIC_PROMPT = """你是结构化抽取器。从下面这段回答中抽出可验证的判断。
（领域术语与判据见文末的【领域补充段】；没有补充段时按通用语义理解。）

硬规则：
1. 每个主体代码（6 位数字）单独成组，不要合并成一个。
   只输出**被正面判断**的主体；作为对比、旁证、举例出现的其他代码（原文说
   「与某主体不同」「不像某某」「参考里那个」），不要输出它们的判断。
2. direction 的周期按两种方式取：
   a) 原文标了 T+1/T+3/T+5/T+10/T+20 → horizon 照抄该标注。
   b) 原文用自然周期词表达 → 按【领域补充段】的周期词映射填 horizon。
   同一主体不同周期可给不同方向。
3. dir 只能取 bullish 或 bearish（词义判据见【领域补充段】）。
4. 下列情况**不是**方向预测，不要输出 direction：条件未成立的条件句、
   纯动作建议而无趋势描述、以及中性表述（判据与例子见【领域补充段】）。
5. level：原文明确给出数值型价位判断时输出一条，price 为数字；
   kind 的合法取值见【领域补充段】。
6. 不要输出任何幅度类数字（判据见【领域补充段】）。
7. p 是「把握度」：填写规则见【领域补充段】，严禁自己估计或编造。
8. quote 必须从原文逐字连续复制一小段（能定位到该判断），不得改写、不得拼接。
   方向类 quote 要带上周期词或方向词本身，让人能看出依据。
9. 原文没写的判断不要补。宁可少抽，不可编造。

只输出 JSON，不要任何解释文字：
{"claims":[{"type":"direction","code":"<6位代码>","horizon":"T+1","dir":"bullish","p":null,"quote":"<原文片段>"},
 {"type":"level","code":"<6位代码>","kind":"<取值见领域补充段>","price":0.0,"quote":"<原文片段>"}]}"""


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _json_of(raw: str) -> Optional[Dict[str, Any]]:
    s = (raw or "").strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.S)
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        data = json.loads(s[i:j + 1])
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _prob_of(item: Dict[str, Any], quote: str) -> Optional[Dict[str, Any]]:
    raw = item.get("p")
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not (0.0 <= val <= 100.0):
        return None
    p = val / 100.0 if val > 1.0 else val
    if not (0.0 <= p <= 1.0):
        return None
    m = _PNOTE_CALIB.search(quote)
    if m and abs(float(m.group(2)) - p) < 0.005:
        return {"p": round(p, 4), "p_source": "calibrated",
                "p_target": "up", "p_horizon": "T+%s" % m.group(1)}
    if _PNOTE_HEUR.search(quote):
        return {"p": round(p, 4), "p_source": "heuristic_confidence"}
    return None


def _dated_horizon(text: str, exec_date: Optional[date],
                   prof: Any) -> Optional[tuple]:
    """按生成日 + 交易日历把「明天/后天/11月20日」换算成档位，`("dated", horizon)`。

    比词表映射准：自然日偏移经日历转成**交易日差**，周末与休市自动跳过
    （周五说的「后天」落在周日，顺延为下周一＝T+2）。无 exec_date 或日历不可用时
    返回 None，由模糊词表或默认档兜底。
    档位桶函数从卡片 `TimeProfile.bucket` 取（对象引用，_time_hooks 实现）。
    """
    if not exec_date or prof.time is None or not callable(prof.time.bucket):
        return None
    t = text or ""
    target: Optional[date] = None
    for w, off in _REL_DAYS:
        if w in t:
            target = exec_date + timedelta(days=off)
            break
    if target is None:
        m = _ABS_DATE.search(t)
        if not m:
            return None
        try:
            target = date(int(m.group(1)) if m.group(1) else exec_date.year,
                          int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
        if target < exec_date:
            return None
    try:
        from app.utils.trading_calendar import is_trading_day, trading_days_count
        k = trading_days_count(exec_date.isoformat(), target.isoformat()) - 1
        if not is_trading_day(target.isoformat()):
            k += 1                      # 落在休市区间 ⇒ 顺延到下一个交易日
    except Exception:
        return None
    return ("dated", prof.time.bucket(max(k, 0))) if k >= 0 else None


def _basis_of(quote: str, hz_llm: str, hz_default: str,
              exec_date: Optional[date] = None, prof: Any = None) -> Optional[tuple]:
    """判定这条方向的周期依据：`(basis, horizon)`，无任何依据返回 None。

    `labeled`  —— quote 自带 `T+N`，或来自多档表格单元格（周期在列头）
    `dated`    —— quote 含「明天/后天/11月20日」等，按回答生成日+交易日历换算
    `inferred` —— quote 含自然周期词（短期/中期/中长线…），按词表映射
    `default`  —— 原文没给任何周期线索，落域默认档（不采信模型自行猜测的周期）；
                  其到期日以回答生成日为基准，故无 exec_date 时不可用

    【域拔插化】合法档位/周期词/日期桶全从卡片 `TimeProfile` 取；
    time 段缺席 ⇒ 直接落 default（能力降级）。
    """
    if prof is not None and prof.time is None:
        return ("default", hz_default)
    hz_ok = tuple(prof.time.horizon_ok) if (prof is not None and prof.time) else ()
    term_map = prof.time.term_map if (prof is not None and prof.time) else ()
    m = _HZ_IN_QUOTE.search(quote or "")
    if m:
        h = "T+%s" % m.group(1)
        return ("labeled", h) if h in hz_ok else None
    dt = _dated_horizon(quote, exec_date, prof)
    if dt:
        return dt
    for words, h in term_map:
        if any(w in quote for w in words):
            return ("inferred", h)
    # 表格多档单元格（「看多 / 看多 / 中性」）或整行带竖线：周期由表头决定，采信模型给的档位
    if ("|" in (quote or "") or "/" in (quote or "")) and hz_llm in hz_ok:
        return ("labeled", hz_llm)
    return ("default", hz_default)


def _looks_directional(text: str, prof: Any = None) -> bool:
    """原文是否同时含周期词与方向词——用于「空结果但有明显方向语义」的定向重试。

    只做存在性判断，不判断极性（极性归 LLM）。周期词/方向词命中即视为「该抽」，
    避免模型偶发返回空数组把整篇方向丢掉。
    【域拔插化】词表从卡片 `time.term_map` / `direction` 段取。
    """
    t = text or ""
    term_map = prof.time.term_map if (prof is not None and prof.time) else ()
    has_term = bool(_HZ_IN_QUOTE.search(t)) or any(
        w in t for words, _h in term_map for w in words)
    axis: tuple = ()
    if prof is not None:
        for bull, bear in (prof.direction or {}).values():
            axis += tuple(bull or ()) + tuple(bear or ())
    has_axis = any(w in t for w in axis)
    return has_term and has_axis


def _level_for(level_map: Dict[str, tuple], subject_kind: str) -> tuple:
    """按 claim 主语类型选 level 词表（段 key 与 subject.kind 同名，如 "stock"）；
    判不出回退 sorted 首个 key（确定性）；段空 ⇒ 空元组（点位类 claim 不产）。
    """
    keys = sorted(level_map or ())
    if not keys:
        return ()
    return tuple((level_map or {}).get(subject_kind) or (level_map or {}).get(keys[0], ()))


def extract_claims(query: str, answer: str, domain: Optional[str] = None,
                   exec_date: Optional[date] = None,
                   policy: Optional[Dict[str, Dict[str, Any]]] = None,
                   max_claims: int = _MAX_CLAIMS,
                   timeout: float = _TIMEOUT_S) -> Optional[List[Dict[str, Any]]]:
    """LLM 解析一条问答的可验证声明。

    闸门不通过返回 `[]`；调用或解析失败返回 `None`（调用方回退 `claims.extract_claims`）。
    """
    from . import claims as _c
    from ..domain_profiles import load_profile

    allow, _reason = _c.intake_gate(query, answer, domain, policy)
    if not allow:
        return []
    if not _c.guess_subject(query, answer, domain, policy)[0]:
        return []

    # 卡片集：显式 domain 优先；否则词面命中 ∩ enabled（执行优先序 = 分数序）。
    # enabled 但无卡片 ⇒ load_profile 抛 ProfileCoverageError 显性（坑 1）。
    if domain:
        doms = [domain]
    else:
        doms = [d for d in _c.hit_domains(f"{query or ''}\n{answer or ''}")
                if _c.domain_enabled(d, policy)]
    profiles: Dict[str, Any] = {}
    degraded: List[str] = []
    try:
        budget = max(1, int(str(os.getenv("QD_MULTIDOMAIN_EXEC_BUDGET") or "3").strip()))
    except ValueError:
        budget = 3
    for i, d in enumerate(doms):
        profiles[d] = load_profile(d)
        if i >= budget:
            # 超预算：降级为不跑抽取但 trace 记录（不裁掉归属，只降级执行，§4.4）
            degraded.append(d)
    used = [d for d in doms if d not in degraded]
    if not used:
        logger.info("[ClaimLLM] 全部域超执行预算，本次不跑抽取（trace）: %s", doms)
        return []
    # 主卡片（校验词表/hz_default 基准）＝ 执行优先序首个
    prof = profiles[used[0]]

    # prompt 拼接（唯一 merge 语义：通用骨架 + 非空 extract 段 append）；
    # trace 记录本次拼接用了哪个域的哪个 prompt 段（决策依据可回看）
    segs = []
    for d in used:
        seg = (profiles[d].prompts or {}).get("extract", "")
        if seg:
            segs.append((d, "extract", seg))
    prompt = _GENERIC_PROMPT
    if segs:
        prompt += "\n\n" + "\n\n".join(s for _d, _k, s in segs)
    logger.info("[ClaimLLM] prompt 拼接: %s%s",
                ", ".join(f"domain={d}, prompt_key={k}" for d, k, _ in segs)
                or "(纯骨架)",
                f"；降级域={degraded}" if degraded else "")

    def _once_items() -> Optional[List[Any]]:
        from ..llm import complete
        resp = complete(
            [{"role": "system", "content": prompt},
             {"role": "user", "content": answer or ""}],
            temperature=0.0, max_tokens=_MAX_TOKENS, timeout=timeout,
        )
        data = _json_of(getattr(resp, "content", "") or "")
        if not isinstance(data, dict):
            return None
        lst = data.get("claims")
        return lst if isinstance(lst, list) else None

    # 同输入同温度仍会偶发返回空数组或非 JSON（服务端不保证确定性），
    # 因此不可解析时重试一次；两次都不可解析才判为失败（回退规则抽取）。
    items: Optional[List[Any]] = None
    for attempt in (1, 2):
        try:
            items = _once_items()
        except Exception as exc:
            logger.warning("[ClaimLLM] 第%d次调用失败: %s: %s",
                           attempt, type(exc).__name__, exc)
            items = None
        if items is not None:
            break
        if attempt == 1:
            logger.warning("[ClaimLLM] 第1次输出不可解析，重试")
    if items is None:
        logger.warning("[ClaimLLM] 两次均不可解析，回退规则抽取")
        return None

    if not items and _looks_directional(answer, prof):
        logger.info("[ClaimLLM] 空结果但原文含周期词+方向词，重试一次")
        try:
            retry = _once_items()
        except Exception as exc:
            logger.debug("[ClaimLLM] 重试失败(沿用空结果): %s", type(exc).__name__)
            retry = None
        if retry:
            items = retry

    # 抽空且原文有方向语义 ⇒ 降级规则抽取（§15.2 #2：部分填/抽空 → 规则兜底，
    # 绝不静默入账 claims=0）。返回 None 让 intake 走 _claims.extract_claims 规则通道；
    # 规则仍空才由 intake 记 claims=0（两通道都试过，非单通道静默）。
    if not items and _looks_directional(answer, prof):
        logger.warning("[ClaimLLM] LLM 抽空(原文有方向语义)，降级规则抽取")
        return None

    # ── 校验参数（按域解析并缓存）：缺陷 3「先归属、后按域校验」──
    # 旧实现一律用 used[0] 主卡片校验，多域时异域 claim 被主卡词表误丢。
    # 现每条 claim 先定域 item_dom（单域直接用 used[0]，多域按归属词表给 quote 打域），
    # 再用**该域自己**的 subject/level/direction/exclude/time 段校验，最后 stamp item_dom。
    # 单域 finance 下 item_dom≡used[0]，校验与旧实现逐字等价（仅末尾由直接 stamp 取代
    # attribute_domains 重算，与规则通道同哲学：域已知就不再猜）。
    _val_cache: Dict[str, dict] = {}

    def _val(d: str) -> dict:
        v = _val_cache.get(d)
        if v is not None:
            return v
        p = profiles.get(d) or load_profile(d)
        s = p.subject
        cp = s.code_pattern
        excl = p.exclude or {}
        v = {
            "prof": p,
            "sub_kind": s.kind,
            "level_kinds": _level_for(p.level, s.kind),
            "axis_default": tuple((p.direction or {}).get("default", ((), ()))),
            "cond_re": re.compile(excl["conditional"]) if excl.get("conditional") else None,
            "advice_re": re.compile(excl["advice"]) if excl.get("advice") else None,
            "hz_ok": tuple(p.time.horizon_ok) if p.time else (),
            "codes": set(re.compile(cp).findall(answer or "")),
            "q_m": re.compile(cp).search(query or ""),
        }
        _val_cache[d] = v
        return v

    na = _norm(answer)
    nb = _norm(re.sub(r"[*_`#>|]", "", answer or ""))
    single_dom = used[0] if len(used) == 1 else None
    out: List[Dict[str, Any]] = []
    dropped = 0

    for item in items:
        if len(out) >= max_claims:
            break
        if not isinstance(item, dict):
            dropped += 1
            continue
        code = str(item.get("code") or "").strip()
        quote = str(item.get("quote") or "")
        kind = str(item.get("type") or "").strip().lower()

        # 缺陷 3：先定该 claim 的域。单域无需归属；多域按归属词表给 quote 打域，判不出回退 used[0]。
        item_dom = single_dom or (_c.attribute_one(f"{query or ''}\n{quote}", used) or used[0])
        v = _val(item_dom)
        sub_kind = v["sub_kind"]
        q_m = v["q_m"]
        # 问句指定唯一标的 ⇒ 一律归到该标的：回答里对比票不是判断对象；正文常不重现代码。
        if q_m and code != q_m.group(1):
            logger.debug("[ClaimLLM] 标的归一 %s→%s (kind=%s)",
                         code or "(空)", q_m.group(1), kind)
            code = q_m.group(1)
        known = set(v["codes"]) | ({q_m.group(1)} if q_m else set())
        # 指数别名兜底（2026-12-11 事故）：大盘/上证类 claim 的 code 常被 LLM 抽成
        # 别名（「大盘」）而非 6 位码——指数问句/回答里都没有 6 位码 ⇒ 指数类 claim
        # 整类被前置丢弃（实测 7/7 全丢、T+N 追责断档）。别名归一到卡片映射的
        # 6 位码后放行（大盘→000001，与 guess_subject 同源）。
        _idx = getattr(getattr(v["prof"], "subject", None), "index_alias", None) or ()
        _alias_map: Dict[str, str] = {}
        if isinstance(_idx, dict):
            _alias_map = {str(a): str(c).split(".")[0] for a, c in _idx.items()}
        elif _idx:
            _alias_map = {str(a): str(c).split(".")[0] for a, c in _idx}
        if code in _alias_map:
            code = _alias_map[code]
        # 白名单补全（2026-12-11 二修）：问句/回答出现**任一**指数别名 ⇒ 其映射码
        # 全部成为合法标的——LLM 已直接抽「000001」（正确），但问句/回答里都没有
        # 该字样字面 ⇒ known 空 ⇒ 又全丢（实测抽出=0 丢弃=9）。别名出现即补。
        _hay = f"{query or ''}\n{answer or ''}"
        for _aa, _cc in _alias_map.items():
            if _aa in _hay:
                known.add(_cc)
        if not re.fullmatch(r"\d{6}", code) or code not in known:
            dropped += 1
            continue
        nq = _norm(quote)
        if not nq or (nq not in na and nq not in nb):
            dropped += 1
            continue

        dom = item_dom
        pol = (policy or {}).get(dom) or {}
        hz_default = str(pol.get("horizon_default")
                         or (v["prof"].policy or {}).get("horizon_default") or "T+3")
        concl = _c._conclusion_text(answer, _c._rules_for(dom))[:300]

        if kind == "direction":
            d = str(item.get("dir") or "").strip().lower()
            if d not in _DIR_OK:
                dropped += 1
                continue
            if (v["cond_re"] is not None and v["cond_re"].search(quote)) or \
                    (v["advice_re"] is not None and v["advice_re"].search(quote)):
                dropped += 1
                continue
            axis = tuple(v["axis_default"][0]) if d == "bullish" else tuple(v["axis_default"][1])
            if not any(w in quote for w in axis):
                dropped += 1
                continue
            hz_llm = str(item.get("horizon") or "").strip().upper().replace(" ", "")
            basis = _basis_of(quote, hz_llm, hz_default, exec_date, v["prof"])
            if basis is None:
                dropped += 1
                continue
            b, hz = basis
            pred: Dict[str, Any] = {"dir": d, "basis": b}
            prob = _prob_of(item, quote)
            if prob:
                pred.update(prob)
            out.append({
                "claim_type": "direction", "subject": code, "subject_kind": sub_kind,
                "horizon": hz, "predicted": pred, "confidence": None,
                "evidence": concl, "source_quote": quote[:400], "domain": dom,
                "due_date": None if v["prof"].time is None else _c.due_date_of(hz, exec_date),
                "seq": len(out),
            })
        elif kind == "level":
            lkind = str(item.get("kind") or "").strip()
            try:
                price = float(item.get("price"))
            except (TypeError, ValueError):
                dropped += 1
                continue
            if lkind not in v["level_kinds"] or price <= 0:
                dropped += 1
                continue
            hz = str(item.get("horizon") or "").strip().upper().replace(" ", "")
            hz = hz if hz in v["hz_ok"] else hz_default
            out.append({
                "claim_type": "level", "subject": code, "subject_kind": sub_kind,
                "horizon": hz, "predicted": {"price": price, "kind": lkind},
                "confidence": None, "evidence": concl, "source_quote": quote[:400], "domain": dom,
                "due_date": None if v["prof"].time is None else _c.due_date_of(hz, exec_date),
                "seq": len(out),
            })
        else:
            dropped += 1

    logger.info("[ClaimLLM] domain=%s 抽出=%d 丢弃=%d", ",".join(used), len(out), dropped)
    # P1-5③（2026-12-15 claim 丢弃率落盘）：抽取丢弃率进 metrics——与 cards runtime
    # card_metric 同格式 JSONL（metrics_readout claim_drop_rate 原料）；fail-open。
    try:
        import time as _t
        from pathlib import Path as _P
        from ..utils.jsonl_io import append_jsonl as _app
        _app(metrics_dir() / "card_metrics.jsonl", [{
            "ts": _t.strftime("%Y-%m-%dT%H:%M:%S"),
            "card_id": "claim_extract", "card_version": 1,
            "metric": "claim_dropped", "value": dropped, "window": "run"}])
    except Exception:
        pass
    # 每条已 stamp 自身归属域（缺陷 3），不再事后 attribute_domains 重算。
    # P1-6（2026-12-13）：校验循环全丢后回退规则通道——此前 return out 静默
    # claims=0（LLM 抽到了但校验全拒=两通道都没走）。原文有方向语义 ⇒ return None
    # 让 intake 走 _claims.extract_claims 规则抽取；规则仍空才记 claims=0。
    if not out and _looks_directional(answer, prof):
        logger.warning("[ClaimLLM] LLM 抽到的 claims 校验全丢(原文有方向语义)，降级规则抽取")
        return None
    return out
