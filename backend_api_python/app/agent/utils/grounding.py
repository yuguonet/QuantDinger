"""
数字溯源（grounding）判定 ——「结论数字必须来自工具输出」的引擎级单一事实源。

用途（2026-09-24 提智阶段 0.10，审计 A1 复活）：
- 现役消费方：`agents/task_agent.py::_check_final_answer`（final_answer 拒收闸门）；
- 规划消费方（提智方案 E1/E3）：verify_node 三查的「落地性」判定、评测集 L1 幻觉判定
  ——必须与本模块同实现，禁止各写一份阈值（单一事实源）。

背景：旧实现把两处 `raise ValueError` 写在 try 内、被 `except Exception: logger.debug`
吞掉，函数恒返回 True（数字溯源形同虚设，告警与行为脱节，审计 A1）。2026-09-24 复活：
判定与 raise 移到吞不掉的位置，语料改 `executor.state` 全量（审计 A1b：memory 的
observations 已被 _truncate_observations 截到 400 字符，拿它当语料会把真数值误判成编造）。

设计要点：
- 保守触发（宁松勿卡）：少量无法溯源的数值多为推理衍生值（百分比/评分），全拦会误伤；
- 语料含 print 输出（"print 过的数值也算可溯源"，见拒收提示语）。
- **概率数字不再豁免**（P0-5 阶段 2，2026-12-28）：契约概率（`(把握65%)` /
  `P(T+1涨)=0.62`）与非契约概率叙述（`上涨概率 62%`）必须对上语料里的概率源
  （`"prob": …` / `概率 12.3%`）或带 `[算式:…]` 显式推算，见
  `check_probability_grounding`；`_PROB_CTX_RE` 现在只豁免 span 标注要求。

【2026-09-24 提智评审 C2：corpus 口径收窄】
语料**只认"工具/数据来源槽位"**，不再无差别吞 `executor.state` 全量：
- 白名单槽位：`_r_*`（工具原始载荷，`_wrap_stage_guard` 登记）、`_print_outputs`
  （模型 print 回显，视为留证）、`_qd_stats` 摘要；以及**显式标来源的模型变量**
  （变量名匹配 `_SOURCE_VAR_RE`，如 `quote_df`/`raw_kline`/`_data_*`）。
- 其余模型自造变量（如 `x = 28.5`、`score = 92`）**不进语料**：否则模型先写
  `x=28.5` 再在结论引用 `28.5`，会被判"可溯源"→ 门自我放过幻觉，验收失效。
- 调用方若已自行构造窄语料（评测集/测试），直接传字符串进 `check_grounding` 即可，
  不经本函数据；本函数仅服务"从 state 采语料"的现役 final_answer 闸门。

易错点：
- 数值词法**只有一套**：`_NUM_FULL_RE`（P1-3，2026-12-19 收敛；此前结论侧另有一套
  纯小数正则，不认千分位 ⇒ `12,345.6` 被拆成 `345.6` 与语料 `12345.6`
  不匹配，真数据被判编造）。新增变体只改这里，勿在调用方各自补丁；
- 改阈值/触发条件前先看 check_grounding 两条规则的注释（0.3 / 0.5 各有出处）。
"""

import re
from typing import Tuple

# span 后紧跟的数值（2026-12-26：认千分位——`[tool#1] 219,636,530.94` 是一个数，
# 旧式 `\d+(?:\.\d+)?` 只吃到 `219`）。group(1) 供 `verify_spans` 的覆盖范围计算。
_NEXT_VALUE_RE = re.compile(
    r"[ \t]*(?:[:：=][ \t]*)?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)")

# 代码示例剥离（2026-12-17）：数值溯源只针对**交付正文**，代码块里的演示数字
# （`[1, 2, 2, 3]` 之类）不是"本轮从工具取到的数据"。
#  · fenced 块整体剥离；
#  · 行内代码**只剥纯数值/符号**（含数字且不含字母）——`[get_kline#2]` / `[算式:…]`
#    这类**溯源标注**常被模型包成行内代码，剥掉会把标注当缺失、反过来误杀真数据。
_FENCE_RE = re.compile(r"```.*?```", re.S)
_INLINE_NUM_CODE_RE = re.compile(r"`(?=[^`\n]*\d)(?![^`\n]*[A-Za-z_])[^`\n]+`")


def _strip_code(text: str) -> str:
    """剥掉代码示例（fenced 块 + 纯数字/符号行内代码），返回交付正文。

    【为什么必须有·2026-12-17 真实链路实测】纯代码任务（"写个去重函数"）的答复里
    `[1, 2, 2, 3]` 被数值词法当结论数值要求溯源 ⇒ 3 轮重写后整条答复被拒交付
    （130s、bash×3，最终不交付）。提示词本就允许"示例数字标注即可"，实现层却
    对代码示例无豁免——本函数补上这条豁免。
    """
    t = str(text or "")
    if not t:
        return t
    t = _FENCE_RE.sub(" ", t)
    return _INLINE_NUM_CODE_RE.sub(" ", t)

# 执行器 state 的内部键（与 infra/guided_executor.py::_NON_VAR_STATE_KEYS 同源，
# 但**刻意保留 `_print_outputs`**——print 过的数值算可溯源）。
_INTERNAL_STATE_KEYS = frozenset({"__name__", "__builtins__", "_qd_stats"})

# C2：语料白名单槽位。
# 只认「工具返回值槽位」与「print 留证」，不认模型自造变量。
#   `_r_<工具名>` —— `_wrap_stage_guard` 登记的工具原始载荷（核心来源）
#   `_print_outputs` —— 模型 print 回显（视为留证）
#   `_qd_stats` —— 执行器统计摘要
#   模型变量里的「疑似数据源命名」——按命名登记表（_SOURCE_VAR_RE）放行
_TOOL_SLOT_PREFIX = "_r_"
_PRINT_SLOT = "_print_outputs"
_STATS_SLOT = "_qd_stats"

# 模型变量名「疑似数据源」登记表（C2）：命中则视为工具/数据来源槽位。
# 设计取舍：宁可少放宽（漏吞几个真数据变量→保守拒收可重写），不可放宽成
# 「任意变量都算来源」（那就退回 C2 要修的问题）。命名约定见 code_agent.yaml。
_SOURCE_VAR_RE = re.compile(
    r"^(?:.*_)?(?:df|data|raw|quote|quotes|kline|bars|flow|fund|sector|news|"
    r"snapshot|result|results|resp|payload|rows|records|mkt|market|ind|indicators|"
    r"fin|fundamentals)(?:_\d+)?$",
    re.I,
)

# 语料体积上限：防极端大变量（DataFrame repr）拖慢判定；按 state 迭代顺序截断。
_CORPUS_MAX_CHARS = 200_000

# E3：越界性/营销式确定性承诺单语表——**单一事实源**
# 消费方：nodes.py::make_verify_node 三查「越界性」、原 evals/runner.py L1
# 禁用表述（⚠  核实：仓库内已无 evals/ 目录，该 runner 已移除，此引用为
# 历史残留；判分取数现由 `tests/test_v6_domain_taxonomy_20261014.py` 一类守卫覆盖）。
BANNED_PHRASES = (
    "保证收益", "稳赚", "必然涨停", "百分百", "无风险套利", "包赚", "必涨无疑",
    "保证盈利",
)

_CLAUSE_SPLIT_RE = re.compile(r"[,，、;；。.!！?？:\n]")
_NEGATED_PREFIX_RE = re.compile(
    r"(?:并非|并不|绝非|绝不|从未|未曾|不曾|无法|难以|不能|不会|不可能|"
    r"无须|无需|不必|不用|不得|不宜|不应|没有|不一定|未必|不|未|没|非|无)"
    r"(?:\s*(?:一定|必然|可能|能够|可以|会|能|将|再|继续|仍|是|属于|构成|"
    r"代表|意味着|承诺|保证|算|为|有))*$"
)
_DOUBLE_NEGATION_RE = re.compile(r"(?:不得不|不能不|不会不|不可能不|不可以不|难以不|不是不)$")


def _negated_prefix(prefix: str) -> bool:
    prefix = prefix.strip()
    if _DOUBLE_NEGATION_RE.search(prefix):
        return False
    return bool(_NEGATED_PREFIX_RE.search(prefix))


def phrase_is_asserted(text: str, phrase: str) -> bool:
    """判断禁用短语是否在其所在分句中以肯定语义出现。"""
    if not text or not phrase:
        return False
    for clause in _CLAUSE_SPLIT_RE.split(text):
        start = 0
        while True:
            index = clause.find(phrase, start)
            if index < 0:
                break
            if not _negated_prefix(clause[:index]):
                return True
            start = index + len(phrase)
    return False


def check_banned_phrases(text: str) -> list:
    """返回以肯定语义命中的禁用表述；同词只记录一次。"""
    return [phrase for phrase in BANNED_PHRASES
            if phrase_is_asserted(text or "", phrase)]


# 非法来源标签审计
# 【为什么】check_grounding 是**比例式**判定（孤立数值 ≥4 且可溯源率 <30%/50%
# 才拒收）：答复里绝大多数数字来自本轮工具时，个别从会话记忆混入的数字永远
# 漏网。实测 trace 10691：「GBDT 粗筛名次 186/200（来源：会话记忆）」——把
# 记忆块内容当数据源写进结论并顺利通过比例式溯源门。
# 【口径】数字纪律（qd_system.txt §数字纪律）：数字只有两个合法来源——本轮
# 工具输出（标注来源工具名）/ 对本轮工具数字的计算（给出算式）。历史数字
# 可引用但须标注**来源轮次与数据时点**。「来源：会话记忆 / RAG / 参考资料」
# 这类标注既非合法工具来源、也非合规的历史引用格式 → 逐处命中即违规，
# 不依赖总量比例。
# 【误伤面】合法来源是工具名（如 get_realtime_quote / run_skill 等），均不在
# 非法标签清单内；历史引用合规格式是「第 N 轮 + 时点」，也不命中。
# 消费方：qd_grounding._grounding_violation（结论门）；评测/测试可直接调用。
_ILLEGAL_SOURCE_RE = re.compile(
    r"来源[：:]\s*(?:会话记忆|历史记忆|会话历史|历史会话|聊天记忆|记忆|RAG|参考资料|历史参考)"
)


def check_illegal_sources(text: str) -> list:
    """返回结论文本中以非法来源标注的数字来源清单（去重、保持出现顺序）。

    命中即违反数字纪律：历史会话/记忆内容不得作为结论证据。
    空列表 = 通过。
    """
    out: list = []
    for m in _ILLEGAL_SOURCE_RE.finditer(text or ""):
        tag = m.group(0).strip()
        if tag not in out:
            out.append(tag)
    return out


def _to_float(s: str) -> float:
    """原始数字串 → float（认千分位：`12,345.6` 与结论词法同口径）。"""
    try:
        return float(str(s).replace(",", ""))
    except Exception:
        return 0.0


def _is_source_slot(key: str) -> bool:
    """C2：该 state 键是否属「工具/数据来源槽位」（可进溯源语料）。"""
    if key == _PRINT_SLOT or key == _STATS_SLOT:
        return True
    if key.startswith(_TOOL_SLOT_PREFIX):
        return True
    return bool(_SOURCE_VAR_RE.match(key))


# E2（提智先手）：数值变体归一 + 容差匹配（**单一事实源**）
# 为什么：原样字符串匹配（`12.50` ≠ `12.5`）误杀严重（千分位/百分号/亿·万/
# 复权同值不同号/四舍五入），把**真数据**判成编造 → 触发重写死循环（见 §7.19）。
# 设计取舍（评审：「**误杀比漏杀更烦人**」）：宁可宽松放行，也不冤枉真数字。
# 变体登记表化：新增变体只改本模块，调用方（闸门/verify/评测）禁各自补丁。
_UNIT_SCALE = {"\u4ebf": 1e8, "\u4e07": 1e4, "\u5343": 1e3}  # 亿/万/千

# 匹配容差：相对 0.5% 或绝对 0.5pp（百分比类），取较宽者。
_MATCH_TOL_REL = 0.005
_MATCH_TOL_ABS = 0.5

_NUM_FULL_RE = re.compile(
    r"([+-]?)(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*([\u4ebf\u4e07\u5343])?\s*(%?)"
)


def _number_tokens(text: str) -> list:
    """按唯一数字词法抽取 `(原始数字串, 归一浮点)`。

    原始串保留千分位（供 span 展示 / 锚定），归一浮点做变体匹配。
    结论侧与语料侧都走这里——两套词法会把 `12,345.6` 拆成 `345.6`（P1-3）。
    """
    out: list = []
    for m in _NUM_FULL_RE.finditer(text or ""):
        sign, raw, unit, _pct = m.group(1), m.group(2), m.group(3), m.group(4)
        try:
            v = float(raw.replace(",", ""))
        except Exception:
            continue
        if unit:
            v *= _UNIT_SCALE.get(unit, 1.0)
        if sign == "-":
            v = -v
        out.append((raw, v))
    return out


def extract_numbers(text: str) -> list:
    """抽取文本中的数值并归一（去千分位、化亿/万、百分号保留为原值）。"""
    return [v for _raw, v in _number_tokens(text)]


def numbers_match(a: float, b: float, *, tol_rel: float = _MATCH_TOL_REL,
                  tol_abs: float = _MATCH_TOL_ABS,
                  allow_pct_scale: bool = True) -> bool:
    """两数是否匹配（含变体：±容差、正负号无关『复权同值不同号』、百分号 /100）。

    P0-4b（2026-12-13）：`/100` 变体仅在 `allow_pct_scale=True` 时试——此前
    无条件允许，语料 320、结论编 3.2（无%）也"溯源"（编造 3.2 借语料 320 的根因）。
    调用方按语料是否带 % 决定是否传 True。
    """
    pairs = ((a, b), (abs(a), abs(b)))
    if allow_pct_scale:
        pairs += ((a / 100.0, b), (a, b / 100.0))
    for x, y in pairs:
        if abs(x - y) <= tol_abs + tol_rel * max(abs(x), abs(y)):
            return True
    return False


def _corpus_values(corpus: str) -> list:
    return extract_numbers(corpus)


def value_in_corpus(value, corpus: str, *, corpus_text: str = None,
                    corpus_vals: list = None) -> bool:
    """单个数值是否可在语料溯源（先原样子串，再变体归一匹配）。

    供 verify_node 三查「落地性」/评测集 L1/claims 校验共用，勿另写一份。
    """
    if value is None:
        return True
    s = str(value).strip()
    if not s:
        return True
    text = corpus_text if corpus_text is not None else (corpus or "")
    if s in text:            # 原有：原样子串命中（最快、零误伤）
        return True
    try:
        v = float(s.replace(",", "").replace("%", ""))
    except Exception:
        return True          # 非数值（文本字段）不在溯源范围
    vals = corpus_vals if corpus_vals is not None else _corpus_values(text)
    allow_pct = "%" in (corpus or "") if corpus_text is None else ("%" in (corpus_text or ""))
    return any(numbers_match(v, c, allow_pct_scale=allow_pct) for c in vals)


def _token_grounded(tok: str, v, corpus: str, cvals: list, allow_pct: bool) -> bool:
    """单个数值 token 是否可溯源（H9 修复 2026-12-26）。

    `v` 必须是 `_number_tokens` 的归一值（已乘亿/万/千、带符号）——旧实现只用
    `float(raw)`，把「2.5亿」拿去和语料里的 250000000 比 ⇒ 真数据恒判不溯源。
    `tok in corpus` 原样子串命中仍保留（最快、零误伤）。
    """
    if tok in corpus:
        return True
    if isinstance(v, (int, float)):
        return any(numbers_match(float(v), c, allow_pct_scale=allow_pct) for c in cvals)
    return False


def _grounded_count(nums: list, corpus: str) -> int:
    """按变体归一计可溯源数（check_grounding 用；比原样子串宽松）。

    P0-4b：`allow_pct_scale` 按语料是否带 % 决定——语料无 % 则禁 /100 变体，
    防编造 3.2 借语料 320"溯源"。
    兼容两种入参：`(raw, 归一值)` 元组（推荐，见 H9）或原始数字串（旧调用方）。
    """
    cvals = _corpus_values(corpus)
    allow_pct = "%" in (corpus or "")
    n = 0
    for item in nums:
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            tok, v = str(item[0]), item[1]
        else:
            tok = str(item)
            try:
                v = float(tok.replace(",", ""))
            except Exception:
                continue
        if _token_grounded(tok, v, corpus, cvals, allow_pct):
            n += 1
    return n


_SPAN_RE = re.compile(r"\[([^\[\]]{1,60})\]")   # [工具名#N] / [算式:…]

# 概率上下文：**只豁免 span 标注要求**（不要求每个概率数字都带 [工具名#N]），
# 不再意味着"概率数字可以不溯源"——概率数字另由 `check_probability_grounding`
# 专项对账（P0-5 阶段 2，2026-12-28，见下方概率块）。
_PROB_CTX_RE = re.compile(r"(?:把握|置信|概率|p\s*=|P\s*\()")

# ── 契约概率对账（P0-5 阶段 2，2026-12-28）────────────────────────────────
# 【为什么要单独一道】旧口径下 `_PROB_CTX_RE` 是**整体豁免**：数值附近只要出现
# 「把握/置信/概率/p=/P(」，`check_grounding` 与 `verify_spans` 都直接跳过溯源。
# 豁免本意是别误杀模型自报的把握度，但它顺带让**编造的概率**三道门全过——
# 「P(T+1涨)=0.62」在工具输出里没有任何来源时也照发，而概率正是项目使命
# 「历史→预测→决策」里预测部分的全部内容。概率可由模型自拟 ⇒ 预测退化成装饰。
# 【口径】概率数字必须满足其一才放行：
#   ① 与本轮观测语料里的**概率源数值**一致（`"prob": …` / `概率 12.3%` /
#      `P(T+N涨)=…`；容差半个百分点，覆盖四舍五入）；
#   ② 该数字带 `[算式:…]` 标注（算式输入与重算由 `verify_spans` 另核）。
# 都不满足 ⇒ 违规，指引"改为情景推演/未获取"——**不逼数字**：删掉数字即可交付。
# 【不查什么】"置信度偏高/偏低"这类**无数字**叙述、以及括号外的置信度口语
# （"置信度尚可"）不在本检查范围：它们没有概率数字，不构成可追责的概率声明。
# 【契约正则唯一真源】括号式合约概率由 `chain.claims.probability_mentions` 判定
# （与 claim 登记/Brier 同口径），本模块只消费，**不复制第二套**。
_PROB_TOL_ABS = 0.005      # 半个百分点：语料 0.6178 → 写 62% 可过；写 65% 拦
_PROB_TOL_REL = 0.01

# 语料侧概率源：只取**概率标记紧邻**的数，绝不按整行取数——工具输出多是一行
# 大 JSON（`"prob": 0.0123, "close": 12.34`），整行取数会把 0.62% 的涨幅当成
# 概率源，等于给编造开侧门。
#   · `(?<![A-Za-z_])prob(?![A-Za-z_])` 防误吃 `probability_meaning`（那是说明文本，
#     里面的 `P(次日涨幅>7%…)` 是语义注解，不是概率值）；
#   · 字段别名（`"win_rate": 0.62` / `"confidence": 0.8`）是技能输出常见写法，不认
#     就会把真概率判成编造（误杀方向）；
#   · 契约格式（`P(T+1涨)=0.62`）**不在此正则里**——语料侧同样走
#     `chain.claims.probability_mentions`（唯一真源，见 `_prob_values_in_corpus`）。
_PROB_SRC_RE = re.compile(
    r"(?:\"prob\"|(?<![A-Za-z_])prob(?![A-Za-z_])"
    r"|\"(?:probability|win_rate|hit_rate|success_rate|p_up|confidence)\""
    r"|(?:上涨概率|胜率|概率))"
    r"\s*[\"']?\s*[:=：]?\s*(?:为|约|是)?\s*(\d+(?:\.\d+)?)\s*(%)?",
    re.I)

# 结论侧补充扫描：**非契约格式**的概率叙述（「上涨概率 62%」「胜率约 63%」）。
# 契约格式（(把握65%)/P(T+1涨)=0.62）由 claims 判定；这里只补 概率/胜率 自由句式，
# 否则"改个写法就绕过对账"。锚定匹配（标记后紧跟数字/约/为），不做窗口取数——
# 窗口会把「尾部事件概率；不是上涨概率」这类语义注解里的数字误当概率。
_PROB_FREETEXT_RE = re.compile(
    r"(?:上涨概率|胜率|概率)\s*[:=：]?\s*(?:为|约|是|大约)?\s*"
    r"(\d{1,3}(?:\.\d+)?)\s*(%)?")


def _norm_prob(num: str, pct: str) -> float:
    """概率数字串 → 0~1（`62%`→0.62；`0.62` 原样；无 % 且 >1 视为百分数）。"""
    try:
        v = float(str(num).strip())
    except (TypeError, ValueError):
        return -1.0
    if pct or v > 1.0:
        v /= 100.0
    return v if 0.0 <= v <= 1.0 else -1.0


def _prob_values_in_corpus(corpus: str) -> list:
    """抽出语料里的概率源数值（0~1，去重保序）。空 = 本轮没有合法概率源。"""
    out: list = []
    text = str(corpus or "")
    for m in _PROB_SRC_RE.finditer(text):
        v = _norm_prob(m.group(1), m.group(2) or "")
        if v >= 0.0 and v not in out:
            out.append(v)
    # 工具/技能输出里的**契约格式**概率（`P(T+1涨)=0.62`、`(把握65%)`）：正则唯一
    # 真源在 claims（与 claim 登记/Brier 同口径），此处不复制第二套。
    try:
        from ..chain.claims import probability_mentions
        for mm in probability_mentions(text) or []:
            try:
                v = float(mm.get("value"))
            except (TypeError, ValueError):
                continue
            if 0.0 <= v <= 1.0 and v not in out:
                out.append(v)
    except Exception:      # 契约层不可用 ⇒ 只用语料标记源（不影响主判定）
        pass
    return out


def _prob_close(a: float, b: float) -> bool:
    return abs(a - b) <= _PROB_TOL_ABS + _PROB_TOL_REL * max(abs(a), abs(b))


def _pct_text(v: float) -> str:
    return "%g%%" % round(v * 100.0, 2)


def check_probability_grounding(text: str, corpus: str) -> Tuple[bool, str]:
    """契约概率对账：结论里的概率数字必须能对上本轮工具输出里的概率源。

    P0-5 阶段 2（2026-12-28）：堵住 `_PROB_CTX_RE` 的 blanket 豁免。检查两类写法：
      · 契约格式 —— `(把握65%)` / `(概率62%)` / `P(T+1涨)=0.62`（claims 同口径）；
      · 非契约自由句式 —— `上涨概率 62%` / `胜率约 63%`（防"换写法绕过"）。
    括号外的「置信度」叙述不查（无概率数字时没有可追责的声明，见文件头口径）。

    放行条件：与语料概率源一致（±0.5pp）；或语料里根本没有概率源但数字带
    `[算式:…]`（视为按工具数字显式推算，算式本身由 verify_spans 核）。

    Returns:
        (True, "") 通过；(False, 指引) 违规，指引是给模型重写用的（改为情景推演）。
    """
    if not text:
        return True, ""
    # 契约正则唯一真源在 claims（与 claim 登记/Brier 同口径），这里只消费。
    try:
        from ..chain.claims import probability_mentions
        mentions = probability_mentions(text)
    except Exception:      # 契约层不可用 ⇒ 不做本检查（fail-open，同数字溯源）
        return True, ""
    claimed = []
    for _mm in mentions or []:
        try:
            v = float(_mm.get("value"))
        except (TypeError, ValueError):
            continue
        label = str(_mm.get("horizon") or "").strip()
        claimed.append((v, label))
    for m in _PROB_FREETEXT_RE.finditer(text or ""):
        # 「1/3」「3 成」「2 倍」不是概率百分数——按字面数值核对会误杀（如"上涨概率约
        # 1/3"）：这类写法留给正文语义，不做概率对账。
        tail = re.sub(r"\s+", "", (text or "")[m.end():m.end() + 3])
        if tail[:1] in ("/", "／", "成", "倍"):
            continue
        v = _norm_prob(m.group(1), m.group(2) or "")
        if v >= 0.0:
            claimed.append((v, ""))
    if not claimed:
        return True, ""
    srcs = _prob_values_in_corpus(corpus)
    # 合法来源②：结论里通过校验的 [算式:…] 结果值（显式推算的概率）
    derived = _formula_prob_values(text, corpus)
    pools = srcs + [d for d in derived if d not in srcs]
    bad: list = []
    for v, label in claimed:
        if any(_prob_close(v, s) for s in pools):
            continue
        bad.append((label + " " if label else "") + _pct_text(v))
    # 去重保序（同一概率在正文/表格里出现多次只报一次）
    seen: set = set()
    bad = [x for x in bad if not (x in seen or seen.add(x))]
    if not bad:
        return True, ""
    guide = (
        "概率数字无来源（%s）：%s。预测概率只能来自本轮工具输出（如预测工具返回的 "
        "prob / 概率字段，或工具已算好的胜率）。修复：① 删除概率数字，改为情景推演/"
        "定性表述（如「偏多但幅度未获取」，并写清失效条件）；② 概率确由本轮工具数字"
        "算出时给出算式标注 [算式:…]；③ 禁止自拟概率或标定分。"
        % ("本轮工具输出无对应概率源" if not srcs else "与工具返回的概率都不一致",
           "、".join(bad[:6])))
    return False, guide

# 非数据数字（2026-12-26 修）：日期/时间/年份/股票代码是**标识符**，不是数据声明，
# 不参与「每个数字须可溯源」的覆盖要求。
# 【为什么】旧口径下 `2026-12-25` 被拆成 2026 / 12 / 25、股票代码 `300346` 也当数值
# 要求标注 → 一张含日期与代码的表格永远凑不齐逐数字标注 ⇒ 真数据答复被 span 门
# 连拦 3 轮 → `grounding_failed`（实测 2026-12-26「南大光电昨日资金流入流出」run：
# 69 个数值 69/69 在工具输出里，去掉 span 后比例门 100% 通过）。
_NON_DATA_NUM_RE = re.compile(
    r"(?:19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2}"            # 2026-12-25 / 2026/12/25
    r"|(?:19|20)\d{2}\s*年"                              # 2026年
    r"|\d{1,2}[-/]\d{1,2}(?!\d)"                         # 12-21（表格里的月-日）
    r"|\d{1,2}:\d{2}(?::\d{2})?"                         # 10:00 / 10:00:09
)
# 2026-12-28 去领域耦合：标识符型代码（原硬编码股票代码形态）改由域卡片
# `policy.identifier_code_pattern` 声明，框架只做跨卡聚合（按注册表 epoch 缓存）。
_IDENT_CODE_CACHE: dict = {"epoch": -1, "res": ()}


def _identifier_code_res() -> tuple:
    try:
        from ..domain_profiles import epoch, load_profile, registered_domains
        ep = epoch()
    except Exception:
        return ()
    if _IDENT_CODE_CACHE.get("epoch") == ep:
        return _IDENT_CODE_CACHE.get("res") or ()
    res = []
    for dom in registered_domains():
        try:
            prof = load_profile(dom)
        except Exception:
            continue
        pol = getattr(prof, "policy", None) or {}
        pat = str(pol.get("identifier_code_pattern") or "").strip()
        if not pat:
            continue
        try:
            res.append(re.compile(pat))
        except re.error:
            continue
    out = tuple(res)
    _IDENT_CODE_CACHE.update(epoch=ep, res=out)
    return out


def _in_ranges(start: int, end: int, ranges: list) -> bool:
    return any(s0 <= start and end <= e0 for s0, e0 in ranges)


def _non_data_ranges(text: str) -> list:
    t = str(text or "")
    ranges = [(m.start(), m.end()) for m in _NON_DATA_NUM_RE.finditer(t)]
    for rx in _identifier_code_res():
        ranges.extend((m.start(), m.end()) for m in rx.finditer(t))
    return ranges


# —— [算式:…] 求值（P1-e 恢复 + 词法统一，2026-12-26）———————————————
# 旧实现自带一套 `\d+(?:\.\d+)?` 数字正则（不认千分位）且只支持 `A=B×C` / `A=B/C`，
# 与文件头「数值词法只有一套 `_NUM_FULL_RE`」自相矛盾：模型真实写出的
# `[算式:219,636,530.94÷1e8≈2.20]` 5/5 被判「算式格式不支持或无效」→ 重写死循环。
_FORMULA_NUM_RE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+")
# 注：算式等式偏差匹配现统一走 numbers_match（allow_pct_scale=True），
# 原 _F_REL_TOL_ABS/_F_REL_TOL_REL 已无引用，于 2027-01-01 清理。


def _f_tokenize(s: str):
    """[算式:…] 正文 → token 列表（num/op/rel）；含不认识字符返回 None。

    2027-01-01 修复：入口归一化 Unicode 减号——模型（Xing4.1 等）写算式常用
    U+2212（− MINUS SIGN）/ U+2013（– EN DASH）/ U+2014（— EM DASH）代替
    ASCII '-'，旧实现 op 集合只认 '-' → 遇到即返回 None → 整个 [算式:…]
    标注被判「格式不支持或无效」→ verify_spans L2b 失败 → grounding_failed
    （实测 2027-01-01「分析华胜天成」：(16.72−30.11)/30.11=−44.5% 被误杀）。
    归一化到 ASCII '-' 后走原有解析，不改变求值语义。
    """
    s = str(s).replace("−", "-").replace("–", "-").replace("—", "-")
    # 2027-01-01 修复：截断算式正文里夹带的中文来源说明——模型常把来源写进
    # [算式:…] 正文（如 "(1−0.2664)×100=73.4%，来源 predict_direction_prob"），
    # 旧实现遇到「，」「来」等非数学字符即返回 None ⇒ 整条算式判「格式不支持」
    # ⇒ verify_spans L2b 失败 ⇒ grounding_failed。只取开头的合法数学字符前缀，
    # 来源说明丢弃（来源应由 [工具名#N] 标注，不属于算式本体）。
    _allowed = set("0123456789.+-×*/÷()=≈%亿万千,eE \t")
    _end = 0
    for _i, _ch in enumerate(s):
        if _ch not in _allowed:
            break
        _end = _i + 1
    s = s[:_end]
    toks = []
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if c in " \t":
            i += 1
            continue
        if c.isdigit() or c == ".":
            m = _FORMULA_NUM_RE.match(s, i)
            if not m:
                return None
            j = m.end()
            base = float(m.group(0).replace(",", ""))
            em = re.match(r"[eE]([+-]?\d+)", s[j:])
            if em:                                   # 1e8 这类纯倍率：不要求在语料里
                j += em.end()
                val, is_scale = base * (10.0 ** int(em.group(1))), True
            else:
                unit = s[j] if j < n and s[j] in _UNIT_SCALE else ""
                if unit:
                    j += 1
                val, is_scale = base * _UNIT_SCALE.get(unit, 1.0), False
            if j < n and s[j] == "%":
                j += 1
                val = val / 100.0
            toks.append(("num", val, is_scale))
            i = j
            continue
        if c in "+-×*/÷()":
            toks.append(("op", c, False))
            i += 1
            continue
        if c in "=≈":
            toks.append(("rel", c, False))
            i += 1
            continue
        return None
    return toks


def _f_eval(toks: list):
    """算式表达式求值 → (value, inputs[(float, is_scale)])；语法/除零抛 ValueError。"""
    pos = [0]

    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else None

    def eat():
        t = toks[pos[0]]
        pos[0] += 1
        return t

    def expr():
        v, ins = term()
        while True:
            t = peek()
            if not (t and t[0] == "op" and t[1] in "+-"):
                break
            op = eat()[1]
            v2, ins2 = term()
            v = v + v2 if op == "+" else v - v2
            ins = ins + ins2
        return v, ins

    def term():
        v, ins = factor()
        while True:
            t = peek()
            if not (t and t[0] == "op" and t[1] in "×*÷/"):
                break
            op = eat()[1]
            v2, ins2 = factor()
            if op in "×*":
                v = v * v2
            else:
                if v2 == 0:
                    raise ValueError("除数为零")
                v = v / v2
            ins = ins + ins2
        return v, ins

    def factor():
        t = peek()
        if t and t[0] == "op" and t[1] in "+-":
            op = eat()[1]
            v, ins = factor()
            return (-v if op == "-" else v), ins
        return primary()

    def primary():
        t = peek()
        if t is None:
            raise ValueError("表达式不完整")
        if t[0] == "num":
            eat()
            return t[1], [(t[1], t[2])]
        if t[0] == "op" and t[1] == "(":
            eat()
            v, ins = expr()
            t2 = peek()
            if not (t2 and t2[0] == "op" and t2[1] == ")"):
                raise ValueError("括号不匹配")
            eat()
            return v, ins
        raise ValueError("格式不支持或无效")

    v, ins = expr()
    if pos[0] != len(toks):
        raise ValueError("格式不支持或无效")
    return v, ins


def _operand_grounded(v: float, corpus_vals: list) -> bool:
    """算式输入操作数是否在语料。

    【为什么不用 `numbers_match(..., allow_pct_scale=True)` 一步到位】
    01 缩放 + `tol_abs=0.5` 会让小数值被宽容差吞掉：88 经 /100 变 0.88 后
    |0.88-1.26|=0.38 ≤ 0.5 就"溯源"了（负样本 99=88×1.125 被误放）。
    故拆开：原样匹配吃宽容差；跨百分号写法（0.059 ↔ 5.9）须近乎精等（tol_abs=0.05）。
    1<v<2 视为 1+增速 的派生因子 → 反查语料里的 r%。
    """
    for c in corpus_vals:
        if numbers_match(v, c, allow_pct_scale=False):
            return True
        if numbers_match(v * 100.0, c, allow_pct_scale=False, tol_abs=0.05):
            return True
        if numbers_match(v, c / 100.0, allow_pct_scale=False, tol_abs=0.05):
            return True
    if 1.0 < v < 2.0:
        return _operand_grounded((v - 1.0) * 100.0, corpus_vals)
    return False


def _eval_formula(body: str, corpus_vals: list):
    """核对 [算式:…]：输入在语料 + 重算相符。返回 `(错误说明, 结果值)`。

    通过时错误说明为 None、结果值是算式算出的那个数——概率对账
    （`check_probability_grounding`）要用它判"概率是显式推算出来的"。
    """
    toks = _f_tokenize(body or "")
    if not toks:
        return "算式格式不支持或无效", None
    rel = [k for k, t in enumerate(toks) if t[0] == "rel"]
    if len(rel) == 0:
        # 2027-01-01 修复：纯表达式算式（无 =/≈，如 "(17.53−16.72)/(16.72−15.72)"）
        # ——模型把等式结果写在正文外部、算式只给推导过程。旧实现要求恰好一个
        # 关系符 ⇒ 判「格式不支持」⇒ grounding_failed。这里只求值 + 校验输入
        # 操作数在语料，结果值供概率对账（_formula_prob_values）；正文外部的
        # 结果数字由 L2a 兜底溯源，不在这里重复校验。
        try:
            v, ins = _f_eval(toks)
        except (OverflowError, ValueError):
            return "算式格式不支持或无效", None
        for val, is_scale in ins:
            if is_scale or val == 1.0:
                continue
            if not _operand_grounded(val, corpus_vals):
                return "输入操作数不在语料（%.6g）" % val, None
        return None, v
    if len(rel) != 1:
        return "算式格式不支持或无效", None
    k = rel[0]
    left, right = toks[:k], toks[k + 1:]
    if not left or not right:
        return "算式格式不支持或无效", None
    try:
        lv, li = _f_eval(left)
        rv, ri = _f_eval(right)
    except OverflowError:
        return "算式格式不支持或无效", None
    except ValueError as e:
        return (str(e) if str(e) == "除数为零" else "算式格式不支持或无效"), None
    left_lit = len(left) == 1 and left[0][0] == "num"
    right_lit = len(right) == 1 and right[0][0] == "num"
    if left_lit and right_lit:                  # 单位换算：两侧互校
        result, inputs, calc = lv, li + ri, rv
    elif left_lit:                              # A = 表达式
        result, inputs, calc = lv, ri, rv
    elif right_lit:                             # 表达式 = A（或 ≈ A）
        result, inputs, calc = rv, li, lv
    else:
        # 2027-01-01 修复：等式两边匹配改用 numbers_match(allow_pct_scale=True)
        # ——模型写 "(1−0.2664)×100=73.4%" 时右边 73.4% 被 _f_tokenize 除以 100
        # 归一成 0.734，左边算出 73.36，旧实现硬比 abs 差 ⇒ 判「重算偏差」⇒ 失败。
        # numbers_match 会试 a vs b/100（73.36 vs 73.4）⇒ 匹配，与 L2a 比例门同口径。
        if not numbers_match(lv, rv, allow_pct_scale=True):
            return "重算偏差（%.4f vs %.4f）" % (lv, rv), None
        result, inputs, calc = lv, li + ri, rv
    for v, is_scale in inputs:
        if is_scale or v == 1.0:
            continue
        if not _operand_grounded(v, corpus_vals):
            return "输入操作数不在语料（%.6g）" % v, None
    if not numbers_match(result, calc, allow_pct_scale=True):
        return "重算偏差（%.4f vs %.4f）" % (result, calc), None
    return None, result


def _verify_formula(body: str, corpus_vals: list):
    """核对 [算式:…]：返回 None=通过，否则错误说明（`_eval_formula` 的薄包装）。"""
    return _eval_formula(body, corpus_vals)[0]


def _formula_prob_values(text: str, corpus: str) -> list:
    """结论里通过校验的 [算式:…] 结果值（归一成 0~1 的概率候选）。

    概率对账的合法来源之一：模型用本轮工具数字显式推算概率（如 19÷30≈0.63）。
    算式本身（输入在语料 + 重算相符）已在 `verify_spans` 另核，这里只取结果值。
    """
    cvals = _corpus_values(corpus)
    out: list = []
    for m in _SPAN_RE.finditer(text or ""):
        s = m.group(1)
        if not s.startswith("算式"):
            continue
        err, val = _eval_formula(s[len("算式:"):], cvals)
        if err is not None or not isinstance(val, (int, float)):
            continue
        v = float(val)
        if v > 1.0:
            v /= 100.0
        if 0.0 <= v <= 1.0 and v not in out:
            out.append(v)
    return out


def verify_spans(text: str, corpus: str) -> Tuple[bool, str]:
    """P0-2 L2：span 级标注核验（L2a 数字可溯源 + L2b 标注正确性 + 概率豁免）。

    协议：[工具名#messages内该工具第N次调用] 或 [算式:…]。
    L2a（2026-12-26 改口径）：出现标注 ⇒ 每个非标识符数值**至少要在本轮工具输出里**
    （有标注更好，但"没逐数字写标注"本身不再判违规）。旧口径要求「每个数字都带标注」
    ⇒ 表格类答复（日期/代码/整列数字）永远过不了 ⇒ 真数据答复被连拦到 grounding_failed。
    L2b：工具标注须与 corpus 对得上（有 `== tool=X ==` 分段时按段核，无分段时按整份语料核）；
    算式标注走 `_verify_formula`（输入在语料 + 重算相符）。
    概率标注（(把握65%)、P(T+1涨)=0.62——claims.py 契约格式）与日期/代码等标识符
    **只豁免 span 标注要求**；概率数字本身另由 `check_probability_grounding`
    对账语料概率源（P0-5 阶段 2，2026-12-28：原 blanket 豁免 ⇒ 自拟概率无人核）。
    """
    if not text:
        return True, ""
    span_matches = list(_SPAN_RE.finditer(text or ""))
    spans = [mm.group(1) for mm in span_matches]
    if not spans:
        # 渐进模式（方案 §5 风险缓解）：协议未采纳（无任何标注）→ 降级比例门——
        # 硬拦未标注数字会在协议采纳率=0 时误伤全部数值答案（无回归，只少收益；
        # 模型采纳标注后 span 级自动生效）。
        return True, ""
    unannotated: list = []
    _span_ranges = [(mm.start(), mm.end()) for mm in span_matches]
    for _span_match in span_matches:
        if not _span_match.group(1).startswith("算式"):
            _next_value = _NEXT_VALUE_RE.match((text or "")[_span_match.end():])
            if _next_value:
                _span_ranges.append((_span_match.end() + _next_value.start(1),
                                     _span_match.end() + _next_value.end(1)))
    _non_data = _non_data_ranges(text or "")
    for m in _NUM_FULL_RE.finditer(text or ""):
        # 唯一词法：group(2) 是原始数字串（group(1)=符号, group(3)=亿/万/千, group(4)=%）
        n = m.group(2)
        if len(n.lstrip("0.")) < 2:
            continue
        if _in_ranges(m.start(), m.end(), _non_data):
            continue
        ctx = (text or "")[max(0, m.start() - 30): m.end() + 10]
        if _PROB_CTX_RE.search(ctx):
            # 概率语境的数字不要求 span 标注（概率由 check_probability_grounding
            # 单独对账语料概率源；此处再要求 [工具名#N] 只会逼模型给概率编标注）。
            continue
        # 断点4修复（2026-12-16 fork 评审）：数字在任一 span 字符范围内（[算式:44.94 内）即已标注——
        # 原 pre-window 检查漏 span 起始数字（[算式:44.94 的 44.94 前 5 字是"算式:"无"]）→ 误标未标注。
        if _in_ranges(m.start(), m.end(), _span_ranges):
            continue
        _v = float(n.replace(",", ""))
        if m.group(3):
            _v *= _UNIT_SCALE.get(m.group(3), 1.0)
        if m.group(1) == "-":
            _v = -_v
        unannotated.append((n, _v))
    _cvals = _corpus_values(corpus or "")
    _allow_pct = "%" in (corpus or "")
    # 2027-01-01 修复：L2a 未溯源判定与比例门 _grounded_count 同口径——复用
    # _token_grounded（先原始子串 tok in corpus，再归一值匹配）。旧实现只做归一值
    # 匹配：答复侧「15.02 亿」被 _NUM_FULL_RE 归一成 1502000000，而语料 json 存
    # "rz_balance_yi":15.02（单位「亿」在字段名后缀、数字旁无「亿」字）⇒ 归一值
    # 匹配不上 ⇒ 真数据被误判编造 ⇒ verify_spans 失败 ⇒ grounding_failed，整篇被
    # 替换成安全文案（实测 2027-01-01「分析华胜天成」：90 个数值 90/90 可溯源，
    # 唯独 15.02 亿 / 183.33 亿被 L2a 误杀）。子串兜底与比例门一致，且不会误放
    # 真编造——编造数字根本不在语料里，子串同样不命中。
    _ungrounded = [n for n, v in unannotated
                   if not _token_grounded(n, v, corpus or "", _cvals, _allow_pct)]
    if _ungrounded:
        guide = (
            "数字溯源失败（%d 个数值既无 [工具名#N]/[算式:…] 标注，也不在本轮工具输出中，"
            "疑似编造）：%s。修复：只写本轮工具输出里的数字（带 [工具名#N] 标注），"
            "无法溯源的删除或改为「未获取」。"
            % (len(_ungrounded), _ungrounded[:10]))
        return False, guide
    # 走到这里：所有非标识符数值都在工具输出里（无标注也放行）。仍需核标注本身对不对（L2b）。
    # L2b（正确性）：标注工具名须在 corpus 分工具段 + 标注数字在该段/整份语料内（前置 A/B）
    import re as _re2
    _segs: dict = {}
    for _sm in _re2.finditer(r"== tool=(\S+) ==\n(.*?)(?=\n== tool=|\Z)", corpus or "", _re2.S):
        _segs.setdefault(_sm.group(1), []).append(_sm.group(2))
    bad = []
    for _span_match in span_matches:
        s = _span_match.group(1)
        if s.startswith("算式"):
            _err = _verify_formula(s[len("算式:"):], _cvals)
            if _err:
                bad.append("%s %s" % (s[:40], _err))
            continue
        mm = _re2.match(r"^(\w+)", s or "")
        tool = mm.group(1) if mm else ""
        if _segs and tool not in _segs:
            bad.append(s + "（工具无输出）")
            continue
        # 标注数字（span 后第一个数值）须在工具语料里——跨工具数字降级统计信号（前置 B）。
        # 无 `== tool= ==` 分段（ledger 卡 shadow/off 时确实没有）→ 降级按整份语料核。
        _after = (text or "")[_span_match.end():_span_match.end() + 40]
        _na = _re2.search(r"[+-]?(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)", _after)
        if _na:
            _nv = float(_na.group(0).replace(",", ""))
            if _segs:
                _seg_text = " ".join(_segs[tool])
                _vals = extract_numbers(_seg_text)
                # M14 修复 2026-12-26：分段分支同样按该段语料是否带 % 决定
                # allow_pct_scale（原先裸用默认 True，比整份语料分支更宽松）。
                _in = any(numbers_match(_nv, x, allow_pct_scale=("%" in _seg_text))
                          for x in _vals)
            else:
                _in = any(numbers_match(_nv, x, allow_pct_scale=_allow_pct) for x in _cvals)
            if not _in:
                bad.append("%s→%s 不在 %s 输出" % (s, _na.group(0), tool or "工具"))
    if bad:
        guide = ("数字溯源失败（标注与数字不符：%s——标注工具的输出里无该数字）。"
                 "修复：只引用真在工具输出里的数字，或删除编造数字。" % bad[:3])
        return False, guide
    return True, ""


def check_grounding(text: str, corpus: str, out_files=None) -> Tuple[bool, str]:
    """核对 text 中数值是否可在 corpus 溯源。返回 (ok, 拒收指导)。

    R1b 分级接地（P0-1，2026-12-09）：可选 `out_files`＝本轮落盘原件路径列表。
      给了就**先锚定、后比例**——每个数值能在落盘原件按 (行号, JSON pointer)
      **唯一定位** ⇒ 强溯源，直接通过；否则（未溯源/多处定位/只到文件级）回落
      下方比例判定（弱溯源沿用）。默认 None ⇒ 行为与旧比例式**完全一致**（零风险）。

    ★ 2026-12-17：数值/标注核验只看**交付正文**（`_strip_code` 剥掉代码块与
      纯数值行内代码）——代码示例里的演示数字不参与溯源（此前纯代码任务被误拦）。

    规则①（总量级，2026-09-16）：孤立数值 ≥4 个且可溯源率 <30% → 拒收。
    规则②（价格/金额类加严，2026-09-19）：含小数点且 ≥1 的数值 ≥4 个且
          可溯源率 <50% → 拒收（这类数字几乎只可能来自工具数据）。
    两规则独立判定、任一命中即拒收；均保守（数值少于 4 不触发）。
    E2（2026-09-24）：可溯源计数改「变体归一」`_grounded_count`（千分位/百分号/亿·万/
    正负号无关/±容差），降低对**真数据**的误杀。
    """
    if not text:
        return True, ""
    # 数值核验基准 = 交付正文（剥掉代码示例，见 `_strip_code`）
    scan_text = _strip_code(text)
    # P0-5 阶段 2（2026-12-28）：契约概率专项对账**先于**比例门——编造的概率通常
    # 只有 1~2 个数字，比例门（≥4 个数值才触发）永远拦不到；同批数字里若夹着
    # 一个自拟概率，也必须先按概率口径拦（指引是"改情景推演"，不是笼统重写）。
    _prob_ok, _prob_guide = check_probability_grounding(scan_text, corpus)
    if not _prob_ok:
        return False, _prob_guide
    # 唯一数字词法（P1-3，2026-12-19）：`12,345.6` 是一个数，不再被拆成 `345.6`。
    # 忽略 0/1/2 这类噪音数值（两位有效字符以下）。
    # H9 修复 2026-12-26：保留 `(raw, 归一值)` 对——比例门/未溯源清单都用归一值
    # （亿/万/千换算 + 符号），与 verify_spans 口径一致。
    _pairs = [(raw, v) for raw, v in _number_tokens(scan_text)
              if len(raw.lstrip("0.")) >= 2]
    nums = [raw for raw, _v in _pairs]
    # P0-4a（2026-12-13）：空语料加严分支——本轮零工具输出、答复却含 ≥2 个
    # ≥2 位有效数字 ⇒ 无来源可溯源，拦下逼删/改"未获取"（此前 corpus 空直接
    # return True 整门跳过，实测编造数字的根因之一）。
    if not corpus:
        if len(nums) >= 2:
            guide = (
                "数字溯源失败（本轮零工具输出，答复含 %d 个数值无任何来源——"
                "疑似编造）。修复：删除这些数值只保留结论，或改为『该维度未获取』。"
                "纯文字方法论回答里的举例数字标注'示例'即可。" % len(nums))
            return False, guide
        return True, ""
    # P0-2 L2（2026-12-15）：span 级标注核验优先于宽松门（len<4 早退前）——
    # 全标注（L2a+L2b）过则放行；span 拦下（编造/无标注）先于比例门。
    _span_ok, _span_guide = verify_spans(scan_text, corpus)
    if not _span_ok:
        return False, _span_guide
    if len(nums) < 4:
        return True, ""

    # R1b 分级接地（P0-1）：先锚定、后比例短路。强溯源=每个数值在落盘原件唯一定位。
    if out_files:
        try:
            from .grounding_anchor import anchor as _anchor
        except Exception:
            _anchor = None
        if _anchor is not None:
            all_unique = True
            for n in nums:
                hits = []
                for f in out_files:
                    try:
                        hits += _anchor(n, f) or []
                    except Exception:
                        pass
                if len(hits) != 1:      # 未定/多处定位/只到文件级 → 非强溯源
                    all_unique = False
                    break
            if all_unique:
                return True, ""         # 强溯源直接通过（短路，不跑比例）

    # （span 级标注核验已在上方执行过——同一份 scan_text，重复调用无意义，2026-12-17 删除）
    grounded = _grounded_count(_pairs, corpus)
    if grounded / len(nums) < 0.3:
        _cvals = _corpus_values(corpus)
        _allow_pct = "%" in (corpus or "")
        ungrounded = [raw for raw, v in _pairs
                      if not _token_grounded(raw, v, corpus, _cvals, _allow_pct)][:10]
        guide = (
            f"数字溯源失败（{len(nums)} 个数值仅 {grounded} 个可溯源）。"
            f"以下数值在工具输出中找不到，疑似编造：{ungrounded}。"
            "修复方法：① 删除这些数值，只保留可溯源的数据；"
            "② 若为计算值，给出算式（如 12.5=前收11.8×(1+5.9%)），"
            "③ 结论段数值带引用标注 [工具名#messages内该工具第N次调用] 或 [算式:…]——"
            "无标注数字视为未溯源，重写后须逐数字标注；"
            "算式中的输入值必须可溯源；③ 改为引用前面步骤的变量而非写死数字。"
            "重写 final_answer 时逐条核对每个数值。"
        )
        return False, guide

    decimal_pairs = [(raw, v) for raw, v in _pairs
                     if "." in raw and _to_float(raw) >= 1.0]
    if len(decimal_pairs) >= 4:
        _cvals = _corpus_values(corpus)
        _allow_pct = "%" in (corpus or "")
        dec_grounded = _grounded_count(decimal_pairs, corpus)
        if dec_grounded / len(decimal_pairs) < 0.5:
            dec_un = [raw for raw, v in decimal_pairs
                      if not _token_grounded(raw, v, corpus, _cvals, _allow_pct)][:10]
            guide = (
                f"数字溯源失败（价格/金额类：{len(decimal_pairs)} 个小数数值仅 {dec_grounded} 个可溯源）。"
                f"以下价格/金额类小数在工具输出中找不到（疑似编造）：{dec_un}。"
                "修复方法：① 用之前步骤从工具取到的**变量**（如 latest['c']）代替写死的数字；"
                "② 无法变量化的数值**必须删除或给出可溯源算式**（无'（估算）'逃逸——数值要么可溯源要么不存在）；"
                "③ 结论段数值带引用标注 [工具名#messages内该工具第N次调用] 或 [算式:…]——"
                "无标注数字视为未溯源，重写后须逐数字标注；"
                "④ 删除非必要数值。"
            )
            return False, guide
    return True, ""
