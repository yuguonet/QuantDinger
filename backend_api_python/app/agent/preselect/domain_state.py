# -*- coding: utf-8 -*-
"""domain_state.py — 数据域表 · 装配 · 域识别（叶子，2026-11-29 P7 拆分）。

【职责】预选管线的"域"知识与运行态单一源：
  · 域三表（DATA_DOMAINS/DATA_DOMAIN_TOOLS/_PREFERRED）与指数治理派生表
    （_INDEX_ONLY/_STOCK_ONLY/_INDEX_ROUTE）——装配入口 `init_domain_tables`；
  · 域识别 `detect_domains`（L0 词面 ∪ plan 声明/派生，方案 §3.2）；
  · 标的锚点识别（`single_target_anchor`，快路由/单标的路径共用的文本判据）。

【为什么独立】变更驱动与管线规则不同（词表随语言、表随拔插、规则随策略）；
且 plan_io/catalog 都需要表——放这里才能零懒 import、零环（tool_index →
domain_state → domain_builder/domain_lexicon 全是叶子链）。

⚠ 表是**原地更新**的容器（消费方导入期绑定对象），重装语义见
  `init_domain_tables` docstring。
"""
from __future__ import annotations

import os
import re
import time
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .domain_builder import build_domain_tables
from ..log import logger
from ..utils.text_match import names_in_text
from .domain_lexicon import DOMAIN_KEYWORDS

__all__ = [
    "DATA_DOMAINS", "DATA_DOMAIN_TOOLS", "MIN_FACE", "MISSELECT_RATIO",
    "init_domain_tables", "check_domain_dict", "detect_domains",
    "single_target_anchor", "_stock_codes_in", "has_domain_hint",
]


# ═══════════════════════════════════════════════════════════════════════════
#  一、数据域表（R1 词典：域 → 触发关键词 + 候选工具）
# ═══════════════════════════════════════════════════════════════════════════
# ★ 2026-11-28 解耦方案 P1（详见同目录《工具面预选解耦方案_20261128.md》）：
#   本表原是「域, 关键词, 工具名」静态大表——工具名集中登记 ⇒ 改名/拔插要
#   人肉同步多处且**静默腐烂**（事故史见方案 §一）。现拆两半：
#     · 域→触发关键词：迁往 `domain_lexicon.py`（用户问法词汇，随语言变）；
#     · 域→候选工具：**由注册表派生**（`domain_builder.build_domain_tables`，
#       输入 = 各工具模块的 `PRESELECT_META`，注册期由 provider 收集）。
#   工具名从此只住工具自己的文件；"补位补出不存在的名字"结构上不可能发生。
#   装配点唯一：`preselect/__init__._assemble_domain_tables`（包导入时执行）。
#
# ⚠️ 候选顺序契约：域内按 (声明序位, 名字) 升序，声明序位 0 = 域首选
#    （lint R1 补位 / fallback 取它）——序位住在各工具模块的 PRESELECT_META。
# ⚠️ check_domain_dict（smoke test_23 每跑）仍在：派生后它是**结构自检**
#    （应恒为空），非注册表名字混入即 FAIL。
# ⚠️ 静态表时代的旧名→新名对照史见 AGENT_DESIGN_v3.md 附录 AP.8。

DATA_DOMAINS: List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = []
DATA_DOMAIN_TOOLS: Dict[str, Tuple[str, ...]] = {}
_PREFERRED: Dict[str, str] = {}

# ── 指数治理派生表（P2，2026-11-28）：从 PreselectMeta 标记派生，勿手写名单 ──
# （取代旧 _FAST_ROUTE_INDEX_ONLY / _INDEX_ONLY_TOOLS / guard 里写死的
#   "technical_analysis" 三份名单；工具在自己文件里标 index_only/index_route/
#   stock_only，本处自动派生。）
_INDEX_ONLY: Set[str] = set()                    # 纯指数/ETF 行情（单标的快路径剔除）
_STOCK_ONLY: Set[str] = set()                    # 个股专用（指数代码出现时剔除）
_INDEX_ROUTE: Dict[str, Tuple[int, bool]] = {}   # name → (路由序, 前置)
_INDEX_ONLY_TOOLS: List[str] = []                # 兼容导出：按路由序的指数语境工具名


def init_domain_tables(meta_by_name: Mapping[str, object]) -> None:
    """装配/重装域三表（正常装配点在 preselect/__init__；拔插演练测试可直呼）。

    ⚠ 原地更新（容器对象身份不变）：消费方多在导入期绑定 `DATA_DOMAIN_TOOLS`
    等对象，重建对象会让他们永远读到空表。
    """
    rows, tools_map, preferred = build_domain_tables(meta_by_name, DOMAIN_KEYWORDS)
    DATA_DOMAINS[:] = rows
    DATA_DOMAIN_TOOLS.clear()
    DATA_DOMAIN_TOOLS.update(tools_map)
    _PREFERRED.clear()
    _PREFERRED.update(preferred)
    _INDEX_ONLY.clear()
    _STOCK_ONLY.clear()
    _INDEX_ROUTE.clear()
    _INDEX_ONLY_TOOLS.clear()
    for _name, _meta in (meta_by_name or {}).items():
        if getattr(_meta, "index_only", False):
            _INDEX_ONLY.add(_name)
        if getattr(_meta, "stock_only", False):
            _STOCK_ONLY.add(_name)
        _r = getattr(_meta, "index_route", -1)
        if _r >= 0:
            _INDEX_ROUTE[_name] = (_r, bool(getattr(_meta, "index_route_front", False)))
    _INDEX_ONLY_TOOLS.extend(sorted(_INDEX_ROUTE, key=lambda n: _INDEX_ROUTE[n][0]))

# 裁剪后的最小工具面（低于此数不再裁——空工具面比冗余更致命）
MIN_FACE = 3

# 「几乎全被判零相关」的比例阈值：达到则说明这次预选整体误判，全部作废
# （旧系统 R4 只判 `剩余 >= MIN_FACE` 才裁，遇到"8 个全无关"会一刀不切地全留，
#   正是天气任务 +136% 的成因——此处补上这条）
MISSELECT_RATIO = 0.7


def check_domain_dict(available_names: Iterable[str]) -> List[str]:
    """词典自检：返回「词典引用了但注册表里不存在」的工具名（应恒为空）。

    旧系统教训：词典与注册表两处漂移 ⇒ 归组摘名后词典失效**无人报警**。
    由 smoke test_23 每次跑，非空即 FAIL。
    """
    avail = set(available_names or ())
    return sorted({t for tools in DATA_DOMAIN_TOOLS.values() for t in tools
                   if t not in avail})


def detect_domains(text: str, plan: Optional[dict] = None,
                   *, include_derived: bool = True) -> List[str]:
    """识别数据域需求（按登记表顺序，去重）。无命中返回 []。

    ★ P5（2026-11-28）语义升级（方案 §3.2）：固定词典只做 L0 高精度信号，
    语义召回交给**已有的那一次预选 LLM 调用**（零新增调用、零新增依赖）：
      · L0 词面精确命中（原有行为）；
      · 通道一：plan 的 `domains` 声明（parse_plan 已做域名校验，此处再兜一层）；
      · 通道二：plan 点名工具的域归属反推（派生域）。
    plan 缺省 ⇒ 退化纯词面，与旧版逐字一致（fail-open）。
    `include_derived=False` 剔除派生域（R4 只认证据时用，见下）。

    ⚠ 使用边界（对方案 §3.2 融合规则的实施偏差，2026-11-28 定案）：
    **派生域只喂加法路径**（R1 补位/域兜底），不喂 R4 裁剪的“相关性证明”——
    用模型自选工具反推的域给模型自选的工具作证是循环论证，会让天气任务误塞
    的股票工具因“同面互证”全部保住（+136% 事故回归）。lint R4 仍只认
    词面/索引/声明域（lint_selection 里有同款注记）。
    """
    s = str(text or "").lower()
    hits: Set[str] = set()
    if s:
        for dom, kws, _tools in DATA_DOMAINS:
            for kw in kws:
                if kw.lower() in s:
                    hits.add(dom)
                    break
    if plan:
        for d in (plan.get("domains") or ()):
            if d in DATA_DOMAIN_TOOLS:
                hits.add(str(d))
        if include_derived:
            for t in (plan.get("tools") or ()):
                for dom, cands in DATA_DOMAIN_TOOLS.items():
                    if t in cands:
                        hits.add(dom)
    return [dom for dom, _kws, _t in DATA_DOMAINS if dom in hits]

def _stock_codes_in(text: str) -> List[str]:
    """文本里的 6 位标的代码（去重，按出现顺序）。"""
    out: List[str] = []
    for m in re.finditer(r"(?<!\d)\d{6}(?!\d)", str(text or "")):
        if m.group(0) not in out:
            out.append(m.group(0))
    return out


def single_target_anchor(text: str) -> Tuple[str, List[str], List[str]]:
    """判定"单一标的"锚点：返回 (类型, 全部锚点, 全部股票名)。

    类型 ∈ {"code", "name", "code+name", ""}；`""` 表示非单标的（0 个或多个）。
    全部锚点为空/1 个时才可能判为单标的 —— 2 个以上一律不当高置信。
    """
    codes = _stock_codes_in(text)
    names = _hit_stock_names_all(text)
    if len(codes) > 1 or len(names) > 1:
        return "", codes + names, names
    if len(codes) == 1 and len(names) == 1:
        return "code+name", codes + names, names
    if len(codes) == 1:
        return "code", codes, names
    if len(names) == 1:
        return "name", names, names
    return "", [], names



# ═══════════════════════════════════════════════════════════════════════════
#  四、域特征闸门（成本闸：要不要花这次 LLM）
# ═══════════════════════════════════════════════════════════════════════════
# 【T4·2026-10-16 扩面】原实现只有「6 位数字」匹配（**匹配股票代码**），
# 变量名 `_CODE_HINT_RE` 与实际语义不符 ⇒ **纯编码请求一律不过闸**
# （实测漏判："python 调试一下这个文件"、"帮我把这段代码改成异步"、
#  "看看 app/agent/qd_agent.py 里 _sync_tool_tiers 怎么实现的"）⇒ 不预选 ⇒
# T2 已移出必注入的编码工具（read/edit/write/glob/grep/task）不会被首轮激活。
# 现按"编码意图"重写，四类信号：
#   ① 6 位标的代码（原信号，保留）；
#   ② 源码文件名（文件扩展名 ⇒ 任务在动工作区文件）；
#   ③ 语言/运行时/工具链名（python / pytest / npm / docker / git …）；
#   ④ 异常名 与 代码动作词/关键字。
# 仍可用 `QD_PRESELECT_HINTS` 覆盖域词、`QD_PRESELECT_GATE=0` 整体关闸。
_CODE_HINT_RE = re.compile(
    r"(?<!\d)\d{6}(?!\d)"                                    # 6 位标的代码
    r"|\.(?:py|js|ts|tsx|jsx|vue|md|json|ya?ml|toml|ini|cfg|sql|sh|ps1|bat)(?![0-9A-Za-z_])"
    r"|(?:backend_api_python|QuantDinger-Vue|app/agent|app[\\/]routes|tests?[\\/][\\w\\-]+)"
    r"|\b(?:python|python3|pytest|npm|pnpm|yarn|node|npx|git|ruff|mypy|flake8|"
    r"black|isort|docker|compose|venv|pip|conda)\b"
    r"|\b(?:traceback|syntaxerror|importerror|modulenotfounderror|typeerror|"
    r"valueerror|keyerror|attributeerror|nameerror|indexerror|runtimeerror|"
    r"zerodivisionerror|exception)\b"
    # 【T4 v2 收窄】`写`/`改` 单字过宽（实测 "帮我写一首诗" 也过闸 ⇒ 白花一次
    # LLM），改为**带宾语**的编码短语；`文件` 单字也挪走（"把这个文件发我"这类
    # 非编码请求会误收），保留"目录/工作区"这类强场景词。
    r"|(?:写个|写一个|写一段|写点|改写|重写|改成|改个|改一下|改这段|加个|加一个|"
    r"重构|调试|报错|异常|脚本|代码|函数|模块|单元测试|跑一下|跑个|跑一遍|"
    r"装包|依赖|编译|部署|崩溃|堆栈|工作区|目录)"
    r"|\b(?:def|class|import|return|async|await|lambda|self)\b"
    r"|\b(?:build|install|compile|lint|typecheck|unittest|refactor|debug)\b",
    re.I,
)

# 通用词（不含领域专有名词）：判断"像不像要动专业工具"的弱特征。
_GENERIC_HINTS = (
    "股", "股票", "个股", "A股", "港股", "美股", "行情", "K线", "k线", "涨停", "跌停",
    "板块", "题材", "概念", "资金流", "主力", "龙虎", "技术面", "均线", "MACD", "KDJ",
    "估值", "财报", "业绩", "选股", "龙头", "强势", "持仓", "仓位", "止损", "止盈",
    "策略", "回测", "大盘", "指数", "涨幅", "跌幅", "反弹", "回调", "突破",
    "stock", "quote", "sector", "ticker",
    "数据", "统计", "查一下", "对比",
    # 【T4】编码/运维域词：与 _CODE_HINT_RE 互补（正则可覆盖的形态走正则，
    # 这里补"词面"信号）。刻意保持精简——过宽会让成本闸失去意义（每轮多花 LLM）。
    "代码", "脚本", "函数", "模块", "文件", "目录", "报错", "异常", "调试", "日志",
    "测试", "用例", "依赖", "环境", "配置", "接口", "命令", "终端", "版本",
)

# ★ 2026-10-14 G5：**单源派生**，闸门词表 = 通用词 ∪ 域词典关键字。
# （2026-11-28 P1 改为从 `DOMAIN_KEYWORDS` 派生：DATA_DOMAINS 已改为装配期
#   填充的派生视图，模块层读它是空表；词表单一事实源不变。）
# 此前两套词表手工并行维护，实测域词典 129 词里有 **100 个**不在闸门里
# （现价 / 北向 / 收盘 / 形态 / 支撑 / macd / 净流入 …）⇒ 这些再明确不过的金融
# 查询**根本进不了** plan+lint 质量路径，只能吃盲兜底（词典首选 ≤4 个）。
# 改为派生后：新增域词自动进闸门，不会再出现"词典认得、闸门不认"的漂移。
#
# ⚠ 行为变更（需知悉）：闸门放行面扩大 ⇒ 更多查询会花一次预选 LLM。
#   这是**回到设计**而非新增行为：`has_domain_hint` 的定位是**成本闸**不是质量闸
#   （见其 docstring："为了不出错干脆不做，把收益一起扔了"是方向错误），
#   真正的误选防线是 lint 的零相关裁剪/整体作废。仍可用 `QD_PRESELECT_HINTS`
#   整体覆盖，或 `QD_PRESELECT_GATE=0` 关闸。
_DEFAULT_HINTS = tuple(dict.fromkeys(
    _GENERIC_HINTS + tuple(w for _d, kws in DOMAIN_KEYWORDS for w in kws)))


# ═══════════════════════════════════════════════════════════════════════════
#  四·补 标的名闸门（2026-10-16 新增，用户要求"用现有 resolve_stock/all_codes 数据"）
# ═══════════════════════════════════════════════════════════════════════════
# 动机：用户按**公司中文名**提问是常见形态（"分析一下贵州茅台"），但域词表与
# `_CODE_HINT_RE` 都覆盖不到 ⇒ 不过闸 ⇒ 不预选。实测该形态改前同样不过闸。
#
# 【为什么是"名单子串扫"而不是逐次调 resolve_stock】
#   · `resolve_stock` 走 basicinfo_db 模糊搜索（单次调用 + 建结果），不适合在
#     闸门这种**同步热路径**里对每个问题都调；
#   · 名单一次加载实测 77ms、5236 只；之后每次匹配 ~0ms（3 字以上子串扫）。
#
# 【为什么最小 3 字】名称分布实测：2 字 1 个、3 字 669、4 字 4463、5 字 101。
#   3 字起可避开绝大多数常用词；已知残留（"农产品""太阳能"等 3 字名）在
#   非股票语境里会误过闸 —— 这正是 docstring 说的"宁可宽"：代价只是一次 LLM
#   + 3k 目录，而**质量**由 lint 的零相关裁剪兜底。可用环境变量调高。
#
# 【通用性】名单来自本地库，不硬编码；库不可用/导入失败 ⇒ 空名单 ⇒ 退回原行为。
_NAME_LIST_TTL_S = 1800.0          # 名单缓存有效期（秒）；0 表示不缓存
_NAME_MIN_LEN = max(2, int(os.getenv("QD_PRESELECT_NAME_MIN_LEN", "3")))
_NAME_GATE_ON = os.getenv("QD_PRESELECT_NAME_GATE", "1") not in ("0", "false", "False")

# 口语简称：用户常省略地域/国别/修饰前缀（"贵州茅台"→"茅台"）。这里的不变量是
# **唯一性**——只有剥离后在**全市场唯一**才纳入别名集合，否则会误判（例："平安"
# 同时命中平安银行与中国平安 ⇒ 丢弃；"茅台"唯一 ⇒ 纳入）。
_NAME_MODIFIER_PREFIXES = (
    "贵州", "中国", "上海", "深圳", "北京", "广州", "天津", "重庆", "新疆", "西藏",
    "内蒙古", "云南", "四川", "湖南", "湖北", "河南", "河北", "山东", "山西", "江苏",
    "浙江", "安徽", "福建", "江西", "陕西", "甘肃", "青海", "宁夏", "海南", "吉林",
    "辽宁", "黑龙江", "广西", "青岛", "厦门", "大连", "宁波", "苏州", "无锡", "杭州",
    "南京", "武汉", "成都", "西安", "济南", "合肥", "长沙", "郑州", "昆明", "太原",
)
_NAME_ALIAS_MIN_LEN = 2

_NAME_CACHE: dict = {"names": None, "aliases": None, "at": 0.0}


def _stock_name_sets() -> tuple:
    """本地库里的 (股票中文名集合, 唯一·口语简称集合) —— 惰性加载 + 进程内缓存。

    失败一律返回两个空集（fail-open，退回原行为）。别名见
    `_NAME_MODIFIER_PREFIXES`：只有剥离前缀后在**全市场唯一**才纳入。
    """
    if not _NAME_GATE_ON:
        return frozenset(), frozenset()
    import time as _t
    now = _t.time()
    cached = _NAME_CACHE.get("names")
    if (cached is not None and _NAME_LIST_TTL_S > 0
            and (now - _NAME_CACHE.get("at", 0.0)) < _NAME_LIST_TTL_S):
        return cached, (_NAME_CACHE.get("aliases") or frozenset())
    names = set()
    alias_count: dict = {}
    try:
        from app.utils.basicinfo_db import get_stock_basic_db
        for row in (get_stock_basic_db().get_all_stocks() or []):
            nm = str((row or {}).get("name") or "").strip()
            if len(nm) >= _NAME_MIN_LEN:
                names.add(nm)
            for pfx in _NAME_MODIFIER_PREFIXES:
                if nm.startswith(pfx) and len(nm) - len(pfx) >= _NAME_ALIAS_MIN_LEN:
                    alias_count[nm[len(pfx):]] = alias_count.get(nm[len(pfx):], 0) + 1
                    break
    except Exception as e:                       # fail-open：库/依赖不可用即退回原行为
        logger.debug("标的名闸门名单加载失败（退回原行为）: %s", e)
        names = set()
        alias_count = {}
    # 唯一性过滤：同一简称对应多只股票 ⇒ 有歧义 ⇒ 整体丢弃（宁可不过闸也不误判）
    aliases = frozenset(a for a, c in alias_count.items() if c == 1)
    frozen = frozenset(names)
    _NAME_CACHE["names"] = frozen
    _NAME_CACHE["aliases"] = aliases
    _NAME_CACHE["at"] = now
    return frozen, aliases


def _hit_stock_names_all(query: str) -> List[str]:
    """问题里出现的**全部**已知股票名（最长优先、不重叠；按出现顺序去重）。

    【为什么返回全部】快路由（T5）要判"是否单一标的"：只返回首个命中的写法会把
    "茅台和五粮液哪个估值便宜"这类**双标的**查询误判成单标的 ⇒ 路由到错误的窄工具集。
    """
    q = (query or "").strip()
    if not q:
        return []
    names, aliases = _stock_name_sets()
    if not names and not aliases:
        return []
    out: List[str] = []
    i, n = 0, len(q)
    while i < n:
        hit = ""
        length = min(12, n - i)                   # 名字最长 6 字；留余量
        while length >= _NAME_ALIAS_MIN_LEN:
            sub = q[i:i + length]
            if sub in names or sub in aliases:    # 全名 / 唯一简称 同权
                hit = sub
                break
            length -= 1
        if hit:
            if hit not in out:
                out.append(hit)
            i += len(hit)                         # 不重叠：跳过已消费片段
        else:
            i += 1
    return out


def _hit_stock_name(query: str) -> str:
    """首个命中的股票名（未命中返回空串）—— 兼容原调用方。"""
    hits = _hit_stock_names_all(query)
    return hits[0] if hits else ""


def has_domain_hint(query: str, hints: Optional[Sequence[str]] = None) -> bool:
    """问题是否带有"需要专业工具"的领域特征。

    【定位·2026-10-01 重构后】这只是**成本闸**：决定要不要为这个任务花一次
    LLM 调用（+ 3k 目录 token）。它**不负责**预选质量——质量由 `lint_selection`
    负责。首版把质量寄托在它身上（没特征就不预选）是方向错误：
    那等于"为了不出错干脆不做"，把收益一起扔了。

    真正的误选防线是 linter 的「零相关裁剪 + 整体作废」：直接判"选出来的工具
    跟这个问题有没有关系"，比"猜这个问题像不像金融问题"更准。

    【2026-10-16 扩面（三路）】
      ① 编码意图：`_CODE_HINT_RE` 重写（原先只匹配 6 位股票代码，纯编码请求全漏）；
      ② 域词表补编码/运维词；
      ③ 标的名兜底：名单来自本地库（`_stock_name_set`），覆盖"按中文名提问"。
    三者都是**放宽**闸门 —— 与本函数"成本闸"定位一致：多花一次 LLM 是可控代价，
    漏掉专业任务（首轮缺工具）才是真损失。`QD_PRESELECT_NAME_GATE=0` 可关第③路。
    """
    q = (query or "").strip()
    if not q:
        return False
    if _CODE_HINT_RE.search(q):
        return True
    words = [w.strip() for w in (hints if hints is not None else _DEFAULT_HINTS) if w.strip()]
    if any(w in q for w in words):
        return True
    # 【2026-10-16】标的名兜底：按公司中文名提问（"分析一下贵州茅台"）既不含 6 位
    # 代码也不含域词 ⇒ 原先不过闸。名单来自本地库，见 `_stock_name_set`。
    return bool(_hit_stock_name(q))

