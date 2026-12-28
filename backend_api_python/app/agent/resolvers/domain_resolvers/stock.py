# -*- coding: utf-8 -*-
"""股票实体解析器（金融领域特化，拔插单元——resolvers/domain_resolvers/）。

【域拔插化步骤 2（2026-12-09）】词表单向注入：构造时收卡片
`DomainProfile.resolver_profile`（separators/verbs/fillers 三张表），本文件
不再自持领域词表、也不反向 `load_profile`（避免绕一圈）。词表真源在
`domain_profiles/finance.py`；未注入时降级为无词表（不剥词，能力降级）。
"""
from __future__ import annotations

import logging
import re
from typing import Optional

from ..base import EntityResolver, ResolveResult

logger = logging.getLogger(__name__)

# D（2026-12-28 缺陷分析 P0-4）：零命中澄清开关。
#   低置信（片段查不到任何标的）在**金融问句**里不再静默放行——问用户要代码，
#   比让模型猜一个标的安全（错答案比没答案更危险）。默认开；
#   QD_RESOLVER_CLARIFY_MISS=0 可只保留旧的 fail-open 行为（排障/误拦时用）。
#   注意：执行期**异常**（DB/搜索不可用）仍 fail-open + warning（bridge 合同 I5）
#   —— 基础设施故障时反问用户没有信息量，由日志与降级链暴露。
def _clarify_miss_enabled() -> bool:
    from ...agent_config import RouteConfig
    return RouteConfig.from_env().resolver_clarify_miss

# 词表（separators/verbs/fillers）已迁卡片 `resolver_profile`，构造时注入
# （下方 `StockResolver.__init__`）；使用方式说明：
#   separators  中文分隔符（拆多标的片段）
#   verbs       股票相关动词（清洗用）
#   fillers     口语填充词（根因修复）：verbs 只剔动词，而最口语的问法
#               "帮我分析一下贵州茅台" 剔完"分析"剩 "帮我一下贵州茅台" —— 整段送
#               search_stocks ⇒ 零命中 ⇒ **名称解析在最常见问法上静默失效**。
#               只在**片段级**剔除首尾填充词（不整句替换）：名中不含这些虚词。
# ★ 交替项必须**长的在前**：正则交替有序，`请` 排在 `请问` 前只会吃掉"请"。
#   逐字约束，改卡片词表时勿重排交替项顺序。


def _strip_fillers(fragment: str, fillers) -> str:
    """剔除片段首尾的口语填充词（可能需多轮：'帮我一下X' → '帮我' → '一下'）。

    Args:
        fragment: 待清洗的名称片段。
        fillers: 卡片注入的填充词正则（None = 不挂载，直接 strip 返回）。
    """
    if fillers is None:
        return fragment.strip()
    prev = None
    cur = fragment
    for _ in range(3):          # 上限防病态输入；正常 1~2 轮收敛
        if cur == prev:
            break
        prev = cur
        cur = fillers.sub('', cur).strip()
    return cur

# 消歧：名称模糊搜索取前 N 个候选以判定歧义。
# 原实现用 limit=1 调 resolve_stock —— DB 至多回 1 条，歧义在结构上不可见，
# 于是"静默取首个候选"，选错标的风险极高（整份分析作废，甚至据错误结论下单）。
# 现拿多候选，无法用精确同名收敛时反问用户（见 base.ResolveResult 澄清契约）。
_AMBIGUOUS_LIMIT = 5    # 拉取候选数（判定歧义用）
_MAX_SHOWN = 5          # 反问时最多列出几个候选

# 整词零命中时的前缀收缩兜底（实测缺口）：
#   "上海新阳76.8的本" 洗成 "上海新阳76.8" → 整词查 0 命中 → 静默 None；
#   "比亚迪该如何进攻和防守" 整词（全 CJK）→ 0 命中 → 同样 None。
# 取片段**开头连续汉字串**逐级右缩（只收「候选名 == 收缩词」的精确命中），
# 多候选一律继续缩不判歧义（兜底路径绝不触发反问，避免  类误拦）。
_CJK_LEAD_RE = re.compile(r'^[\u4e00-\u9fa5]+')
_FALLBACK_MAX_QUERIES = 8


def _expand_stock_query(user_input: str, entities: list[dict]) -> str:
    """将股票分析指令扩写为完整指令。

    Args:
        user_input: 原始用户消息
        entities: 解析出的实体列表 [{code, name, type}, ...]

    Returns:
    扩写后的指令，如 "分析贵州茅台(600519): 帮我看看最近能不能买"
    """
    if not entities:
        return user_input

    # 构建实体描述：名称(代码)
    entity_parts = []
    for e in entities:
        if e.get('name') and e.get('code'):
            entity_parts.append(f"{e['name']}({e['code']})")
        elif e.get('code'):
            entity_parts.append(e['code'])
    entity_desc = ",".join(entity_parts)

    # 注入实体信息
    expanded = user_input
    for e in entities:
        if e.get('name') and e.get('code'):
            _pair = f"{e['name']}({e['code']})"
            if _pair in expanded:
                continue            # 已被字面标注过（避免 (600392)(600392) 双写）
            if e['name'] in expanded:
                expanded = expanded.replace(e['name'], _pair, 1)
            elif e['code'] in expanded:
                expanded = expanded.replace(e['code'], _pair, 1)

    return expanded


# ── 纯字面股票名标注（2026-12-27，用户裁定方向）────────────────────────────
# 「分析盛和资源」→「分析盛和资源(600392)」：只做**完整股票简称**的词表精确替换
# （最长优先），不做领域判断/不做模糊搜索/不判歧义；agent 直接读到代码。
# 名称索引全量缓存（QD_STOCK_NAME_INDEX_TTL 秒，默认 600）；DB 不可用 ⇒ 原文原样。
_NAME_INDEX: dict = {}
_NAME_INDEX_RE = None
_NAME_INDEX_AT = 0.0
_NAME_INDEX_LOCK = None
_NAME_ANNOTATED_TAIL_RE = re.compile(r"^\((?:\d{6}|[A-Za-z]{2}\d{6})\)")
# 全词匹配守卫（2026-12-27 用户裁定）：股票简称后紧跟地名/机构等词尾时说明它是
# 更长词的一部分（「贵州茅台镇」「看茅台镇天气」），不得加代码。
_NAME_WORD_EXTEND_CHARS = "镇市县区省乡村路街道巷号店局站网园馆楼厂"
_NAME_WORD_EXTEND_PREFIXES = ("公司", "集团", "股份")


def _name_index():
    """全量 active 股票 简称→代码（进程缓存 + 合并正则，最长优先）。"""
    global _NAME_INDEX, _NAME_INDEX_RE, _NAME_INDEX_AT, _NAME_INDEX_LOCK
    import os as _os
    import threading as _threading
    import time as _time
    if _NAME_INDEX_LOCK is None:
        _NAME_INDEX_LOCK = _threading.Lock()
    try:
        ttl = int(_os.getenv("QD_STOCK_NAME_INDEX_TTL", "600") or "600")
    except ValueError:
        ttl = 600
    if _NAME_INDEX and (_time.time() - _NAME_INDEX_AT) < ttl:
        return _NAME_INDEX, _NAME_INDEX_RE
    with _NAME_INDEX_LOCK:
        if _NAME_INDEX and (_time.time() - _NAME_INDEX_AT) < ttl:
            return _NAME_INDEX, _NAME_INDEX_RE
        try:
            import concurrent.futures as _cf

            def _load():
                from app.utils.basicinfo_db import get_stock_basic_db
                return get_stock_basic_db().get_all_stocks(status="active")

            with _cf.ThreadPoolExecutor(max_workers=1) as _pool:
                rows = _pool.submit(_load).result(timeout=10)
            idx = {}
            for r in (rows or []):
                nm = str(r.get("name") or "").strip()
                sym = str(r.get("symbol") or "").strip()
                if nm and sym and nm not in idx:
                    idx[nm] = sym
            if idx:
                pat = "|".join(re.escape(n) for n in sorted(idx, key=len, reverse=True))
                _NAME_INDEX, _NAME_INDEX_RE = idx, re.compile(pat)
                _NAME_INDEX_AT = _time.time()
        except Exception:
            pass
    return _NAME_INDEX, _NAME_INDEX_RE


def _literal_annotate(text: str):
    """把文本里出现的完整股票简称就地追加 ``(代码)``；返回 (新文本, [(code, name)...])。

    纯字面：最长优先、精确全名、不判领域/不模糊/不歧义；已紧跟 ``(代码)`` 不重标。
    """
    try:
        idx, pat = _name_index()
        if not text or not idx or pat is None:
            return text, []
        hits = []
        out = []
        pos = 0
        for m in pat.finditer(text):
            s, e = m.span()
            if s < pos:
                continue
            nm = m.group(0)
            code = idx.get(nm)
            if not code:
                continue
            if _NAME_ANNOTATED_TAIL_RE.match(text[e:e + 12]):
                continue
            # 全词匹配：后接地名/词尾字符 ⇒ 属于更长词（茅台镇…），不标注
            _nxt = text[e:e + 1]
            if (_nxt and _nxt in _NAME_WORD_EXTEND_CHARS) or text.startswith(
                    _NAME_WORD_EXTEND_PREFIXES, e):
                continue
            out.append(text[pos:s])
            out.append(f"{nm}({code})")
            pos = e
            if (code, nm) not in hits:
                hits.append((code, nm))
        if not hits:
            return text, []
        out.append(text[pos:])
        return "".join(out), hits
    except Exception:
        return text, []


# 代码类请求闸门（新增）
# 实测事故：`用 read 工具读一下 app/agent/qd_config.py 的前 20 行…`
#   → 本解析器把片段 "20" 当标的名，`_candidates("20")` 命中 5 只 ⇒ 判"歧义"
#   → 直接反问用户（qd_service 的 clarify 分支 **不进 agent**、不跑预选、0 次工具调用）。
# 与本文档头部"只在有把握时才扩写"同一立场：**解析器不该对明显不是股票问题的输入表态**。
# ⚠ 刻意**不复用**预选侧旧 `_CODE_HINT_RE`（已随域特征闸门退役）：
#   那个太宽（含"脚本/代码/写个/改一下"），会把「分析 600519 的代码实现」这类
#   真股票请求误挡。这里只挡"**动文件**"的强信号。
_CODE_PATH_RE = re.compile(
    r"\b[\w\-./\\]+\.(?:py|js|ts|tsx|jsx|vue|md|json|ya?ml|toml|ini|cfg|sql|sh|ps1|bat)\b"
    r"|(?:backend_api_python|QuantDinger-Vue|app/agent|app[\\/]routes)"
    r"|tests?[\\/][\w\-]+\.py",
    re.I,
)
# 代码动作词 × 文件/脚本类词：两者**同时**出现才算（避免"帮我写首诗"这类误伤）
_CODE_ACTION_RE = re.compile(
    r"(?:读|看|改|写|重构|重写|调试|跑|执行|迁移|移动|删除|新建|创建|加|实现|优化|修复|"
    r"排查|定位|审计|梳理|整理|落地|接入|接线|收口|补)"
    r"|\b(?:read|edit|write|refactor|rewrite|debug|run|move|rename|fix|install|build|"
    r"compile|lint|migrate|wire)\b",
    re.I,
)
_CODE_OBJECT_RE = re.compile(
    r"(?:文件|目录|脚本|模块|函数|代码|源码|工程|仓库|埋点|依赖|报错|堆栈|逻辑|入参|"
    r"调用链|测试|用例|配置)"
    r"|\b(?:file|dir|docs?|module|function|code|script|repo|patch|diff|logic|test)\b",
    re.I,
)
# 裸代码信号：无需与动作词/对象词搭配，命中即视为代码类请求。
# （实测补："npm install 之后 build 失败" 只有工具链名与失败语义，组合判据不成立。）
_RAW_CODE_RE = re.compile(
    r"(?:编译|构建|打包|类型检查|lint|单测|单元测试)\s*(?:失败|报错|不通过|挂了|过了)"
    r"|(?:报错|报了个错|异常|崩溃|堆栈|traceback|stack ?trace)"
    r"|\b(?:npm|pnpm|yarn|npx|pytest|pip|conda|docker|git|ruff|mypy|flake8|black|isort)\b"
    r"|\b(?:syntaxerror|importerror|modulenotfounderror|typeerror|valueerror|keyerror|"
    r"attributeerror|nameerror|indexerror|runtimeerror|zerodivisionerror)\b"
    r"|\btests?/[\w\-]+\.py\b",
    re.I,
)

# 显式 6 位标的代码（用户给了标的 ⇒ 豁免闸门，正常解析）
_STOCK_CODE_EXPLICIT_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")


def _looks_like_code_request(text: str) -> bool:
    """是否"动文件"的代码类请求（⇒ 实体解析应让路）。

    豁免：文本里出现**显式 6 位标的代码**时不挡 —— 那说明用户确实在谈某只股票
    （如「分析 600519 的代码实现」），解析器该正常工作。
    """
    s = str(text or "")
    if not s.strip():
        return False
    if _STOCK_CODE_EXPLICIT_RE.search(s):
        return False
    if _CODE_PATH_RE.search(s):
        return True
    if _RAW_CODE_RE.search(s):
        return True
    return bool(_CODE_ACTION_RE.search(s) and _CODE_OBJECT_RE.search(s))


class StockResolver(EntityResolver):
    """股票实体解析器。

    解析用户输入中的股票代码或名称，支持多股：
      - "分析300129" → entities=[{code: "300129"}]
      - "分析南威软件和雪天盐业" → entities=[{code: "603636"}, {code: "600929"}]
      - effective_input 含标准分析指令

    无法唯一确定时**反问**而非猜（2026-09-13）：
      - "分析平安" → 匹配多只（中国平安/平安银行…）→ clarify_question，要求用户确认
      - "分析万科A" → 精确同名收敛 → 正常解析
    6 位代码天然唯一，不触发反问。

    【词表注入】构造参数 `resolver_profile`（卡片 resolver_profile 段）：
    separators/verbs/fillers；缺项 = 该项不挂载（能力降级）。
    """

    def __init__(self, resolver_profile=None):
        """注入域词表（单向：卡片 → resolver，不反向读注册表）。

        Args:
            resolver_profile: {separators/verbs/fillers: 正则串}；None = 全不挂载。
        """
        prof = resolver_profile or {}

        def _c(key):
            s = prof.get(key) or ""
            return re.compile(s) if s else None

        self._separators = _c("separators")
        self._verbs = _c("verbs")
        self._fillers = _c("fillers")
        # D（2026-12-28）：零命中澄清（意图词 / 非个股泛词）——卡片未声明则整条规则不挂载
        self._clarify_intent = _c("clarify_intent")
        self._clarify_exclude = _c("clarify_exclude")

    def _miss_needs_clarify(self, user_input: str, fragment: str) -> bool:
        """该零命中片段是否应升级为澄清反问（D，2026-12-28）。

        三道门（全部满足才反问，宁缺勿滥）：
          ① 开关开 + 卡片声明了 clarify_intent/clarify_exclude（缺声明 = 不挂载）；
          ② 问句带"问某只票"的意图词（泛问句不表态）；
          ③ 片段自身不含盘面/池/面类泛词，且长度像名称（2~10 字、非纯数字）。
        """
        if not _clarify_miss_enabled():
            return False
        if self._clarify_intent is None or not self._clarify_intent.search(str(user_input or "")):
            return False
        frag = str(fragment or "").strip()
        if len(frag) < 2 or len(frag) > 10 or frag.isdigit():
            return False
        if self._clarify_exclude is not None and self._clarify_exclude.search(frag):
            return False
        return True

    def resolve(self, user_input: str) -> Optional[ResolveResult]:
        try:
            from app.utils.basicinfo_db import get_stock_basic_db
        except ImportError:
            return None
        # 直接走底层 canonical 实现 basicinfo_db.search_stocks（resolve_stock 工具即其封装）。
        # 不再 import 工具包装层，避免破坏拔插式单一真相源。
        # akshare 等数据源为同步 DB/HTTP，在 async chat_node 中直接调用会阻塞事件循环
        #（同一 worker 的其他会话全部卡住，审计）。包一层线程隔离。

        def _search(keyword: str, limit: int):
            return get_stock_basic_db().search_stocks(keyword, limit=limit)

        def _resolve_async(keyword: str, limit: int = 1):
            import concurrent.futures as _cf
            with _cf.ThreadPoolExecutor(max_workers=1) as _pool:
                return _pool.submit(_search, keyword, limit).result(timeout=10)

        def _exact_name(keyword: str):
            """按名称精确查单只（get_stock：symbol/name 精确），同样线程隔离+超时。

            修（2026-12-27）：`search_stocks` 的 LIKE 分支是 `ORDER BY symbol LIMIT
            limit*2`——短词命中多只会把精确同名挤出窗口；且分隔符含「和」会把
            「盛和资源」拆成「盛」「资源」。精确同名优先查询不受两者影响。
            """
            def _go():
                return get_stock_basic_db().get_stock(keyword)
            try:
                import concurrent.futures as _cf
                with _cf.ThreadPoolExecutor(max_workers=1) as _pool:
                    return _pool.submit(_go).result(timeout=10)
            except Exception as e:
                _mark_db_fail("get_stock", e)   # 精确查抛 = 库/超时故障（非"查无此名"）
                return None

        def _candidates(keyword: str) -> list:
            """名称模糊搜索的候选列表（空=未匹配）。长度>1 表示无法唯一确定。"""
            # 精确同名优先：命中即唯一候选（避免 LIKE 按 symbol 截断漏掉精确项）
            if keyword and not keyword.isdigit():
                hit = _exact_name(keyword)
                if (isinstance(hit, dict) and hit.get("symbol")
                        and str(hit.get("status") or "active") == "active"):
                    return [{"code": hit.get("symbol"), "name": hit.get("name", "")}]
            try:
                rows = _resolve_async(keyword, limit=_AMBIGUOUS_LIMIT)
            except Exception as e:
                _mark_db_fail("search_stocks", e)
                return []
            if not isinstance(rows, list):
                # 契约是 list；非 list 只可能来自异常路径（已吞掉的那种）
                _mark_db_fail("search_stocks", TypeError("非 list 返回: %r" % type(rows)))
                return []
            return [{"code": r.get("symbol"), "name": r.get("name", "")}
                    for r in rows if r.get("symbol")]

        _fb_budget = [_FALLBACK_MAX_QUERIES]
        # P0-4 残余（2026-12-28）：库不可用 vs 名称零命中必须分开。
        # `basicinfo_db.search_stocks` 内部把 DB 异常吞成空列表（只在 debug 日志留痕），
        # 精确查 `get_stock` 则会抛 —— 前者"故障"和后者"查无此名"在解析器眼里长得一样，
        # 旧行为会把**基础设施故障**升格成"简称可能写错"反问用户（甩锅 + 与
        # 文件头/`bridge`「执行期异常 fail-open」契约自相矛盾）。这里记一面失败旗：
        # 本轮任何查询抛过异常 ⇒ 零命中不再触发反问，退回 fail-open。
        _db_fail = [False]

        def _mark_db_fail(where: str, err: Exception) -> None:
            if not _db_fail[0]:
                _db_fail[0] = True
                logger.warning("[StockResolver] 股票库查询失败（本轮零命中不反问，fail-open）"
                               " %s: %s: %s", where, type(err).__name__, err)

        def _shrink_hit(keyword: str) -> list:
            m = _CJK_LEAD_RE.match(keyword or "")
            if not m:
                return []
            cur = m.group(0)
            while len(cur) >= 2 and _fb_budget[0] > 0:
                _fb_budget[0] -= 1
                cands = _candidates(cur)
                if not cands:
                    cur = cur[:-1]
                    continue
                exact = [c for c in cands if c.get('name') == cur]
                if exact:
                    return exact[:1]
                cur = cur[:-1]
            return []

        entities = []

        # 0. 纯字面股票名标注（2026-12-27）：用户消息里的完整股票简称就地追加 (代码)
        #    ——「分析盛和资源」→「分析盛和资源(600392)」。不做领域判断/不模糊/不歧义，
        #    下面第 1 步的 6 位码提取会直接认出 600392 ⇒ 不再走拆词模糊路径。
        text_in, _named = _literal_annotate(user_input)
        for _c, _n in _named:
            entities.append({"code": _c, "name": _n, "type": "stock"})

        # 1. 提取所有6位股票代码（前后不能紧跟数字）
        codes = re.findall(r'(?<!\d)(\d{6})(?!\d)', text_in)
        for code in codes:
            if any(e.get("code") == code for e in entities):
                continue            # 字面标注已收（避免重复查名/重复入列）
            # 查询代码对应的名称
            name = ""
            try:
                rows = _resolve_async(code, limit=1)
                if isinstance(rows, list) and rows:
                    name = rows[0].get("name", "")
            except Exception:
                pass
            entities.append({"code": code, "name": name, "type": "stock"})

        # 2. 提取中文股票名称（去掉动词后按分隔符拆分）
        clean_input = (self._verbs.sub('', text_in) if self._verbs is not None
                   else text_in).strip()
        # 已字面标注的「名称(代码)」整段先移除：否则「和」分隔符会把已解析的名字再
        # 拆出「资源」等碎片（"盛和资源(600392)" → "盛"+"资源"）而误触发歧义反问。
        for _c, _n in _named:
            clean_input = clean_input.replace(f"{_n}({_c})", "")
        for code in codes:
            clean_input = clean_input.replace(f"({code})", "").replace(code, "")
        clean_input = clean_input.strip()

        # 代码类请求让路：本解析器不该对"动文件"的请求表态
        # （否则片段里的数字会被当成标的候选 ⇒ 歧义反问 ⇒ 整轮不进执行）。
        if _looks_like_code_request(user_input):
            logger.info("[StockResolver] 代码类请求，跳过实体解析: %s",
                        str(user_input)[:60])
            return None

        ambiguous = []      # [(关键词, [候选, ...]), ...] 无法唯一确定 → 反问
        missing = []        # D：零命中片段（查不到任何标的）——低置信，可升级为反问
        if clean_input:
            # 整段精确同名优先（2026-12-27 修）：分隔符含「和」，「盛和资源」会被
            # 拆成「盛」+「资源」→ 只拿「资源」去模糊搜出 5 只无关候选 ⇒ 误判歧义
            # 反问（实测事故：分析盛和资源 → 匹配到 5 只资源股，真身 600392 不在列表）。
            # 拆分前先拿整段做一次精确同名查询，命中即直接作为唯一标的。
            _whole = _exact_name(clean_input)
            if (isinstance(_whole, dict) and _whole.get("symbol")
                    and str(_whole.get("status") or "active") == "active"):
                entities.append({"code": _whole["symbol"],
                                 "name": _whole.get("name", ""), "type": "stock"})
                clean_input = ""
        if clean_input:
            raw_names = [n.strip() for n in
                         (self._separators.split(clean_input)
                          if self._separators is not None else [clean_input])
                         if n.strip() and len(n.strip()) >= 2]
            # 片段先去口语填充词再去查：命中率的关键（见 _FILLERS 注释）。
            # 清洗后变短于 2 字（如"好"）即丢弃——那本来就不是标的名。
            names, _seen_n = [], set()
            for _rn in raw_names:
                _sn = _strip_fillers(_rn, self._fillers)
                if len(_sn) >= 2 and _sn not in _seen_n:
                    _seen_n.add(_sn)
                    names.append(_sn)
            for name in names:
                if name in [e['code'] for e in entities]:
                    continue
                try:
                    cands = _candidates(name)
                except Exception as e:
                    logger.debug("[StockResolver] 解析 '%s' 跳过: %s", name, e)
                    continue
                if not cands:
                    _fb = _shrink_hit(name)
                    if _fb:
                        entities.append({"code": _fb[0]['code'],
                                         "name": _fb[0].get('name', ''),
                                         "type": "stock"})
                    else:
                        missing.append(name)     # D：零候选 + 收缩兜底也零命中
                    continue
                if len(cands) > 1:
                    # 精确同名优先收敛：只有一个候选与用户原词完全一致时不算歧义
                    # （如"万科A"这类完整名，避免被模糊匹配拖进无谓反问）
                    exact = [c for c in cands if c.get('name') == name]
                    if len(exact) != 1:
                        ambiguous.append((name, cands))
                        continue
                    cands = exact
                entities.append({"code": cands[0]['code'],
                                 "name": cands[0].get('name', ''), "type": "stock"})

        # 去重
        seen = set()
        unique = []
        for e in entities:
            if e['code'] and e['code'] not in seen:
                seen.add(e['code'])
                unique.append(e)

        # 无法唯一确定标的 → 按通用澄清契约反问，不猜着执行。
        # 反问优先于"已解析出的部分实体"：信息不全就往下跑，结论可能整体作废。
        if ambiguous:
            parts = []
            for kw, cands in ambiguous:
                opts = "、".join(f"{c['name']}({c['code']})" for c in cands[:_MAX_SHOWN])
                more = f" 等 {len(cands)} 只" if len(cands) > _MAX_SHOWN else ""
                parts.append(f"「{kw}」匹配到 {len(cands)} 只{more}：{opts}")
            question = ("无法唯一确定要分析的标的，请确认：" + "；".join(parts)
                        + "。可直接回复股票代码。")
            logger.info("[StockResolver] 标的歧义反问: %s", question[:120])
            return ResolveResult(
                entities=[{"type": "entity_clarify", "question": question}],
                entity_code="", entity_name="", entity_type="entity_clarify",
                effective_input=f"{user_input} 【标的待澄清】{question}",
                clarify_question=question,
            )

        if not unique:
            # D（2026-12-28 缺陷分析 P0-4）：零命中 ⇒ 反问要代码，不再静默放行
            # （"分析×安科技" 拼错时旧行为是无声跳过解析，模型只能凭字面猜标的）。
            # 仅当**一个实体都没解析出**时触发——已解析出部分标的不打断。
            # P0-4 残余（2026-12-28）：本轮查询抛过异常（库不可用/超时）⇒ 零命中是
            # 故障的副产物，不能反问"简称写错"（见 `_mark_db_fail`），退回 fail-open。
            if missing and not _db_fail[0]:
                cand = [m for m in dict.fromkeys(missing)
                        if self._miss_needs_clarify(user_input, m)]
                if cand:
                    question = ("没找到与「%s」对应的股票（简称可能写错，或不在当前 A 股列表）。"
                                "请确认名称，或直接给 6 位代码。"
                                % "」「".join(cand[:3]))
                    logger.info("[StockResolver] 零命中澄清反问: %s", question[:120])
                    return ResolveResult(
                        entities=[{"type": "entity_clarify", "question": question}],
                        entity_code="", entity_name="", entity_type="entity_clarify",
                        effective_input=f"{user_input} 【标的待澄清】{question}",
                        clarify_question=question,
                    )
            return None

        # 构建结果
        entity_code = ",".join(e['code'] for e in unique)
        entity_name = ",".join(e['name'] for e in unique if e['name'])
        entity_type = "stock"

        # 扩写：注入实体信息 + 默认分析参数
        effective_input = _expand_stock_query(user_input, unique)

        return ResolveResult(
            entities=unique,
            entity_code=entity_code,
            entity_name=entity_name,
            entity_type=entity_type,
            effective_input=effective_input,
        )
