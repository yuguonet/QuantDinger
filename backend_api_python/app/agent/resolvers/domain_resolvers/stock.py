# -*- coding: utf-8 -*-
"""股票实体解析器（金融领域特化，拔插单元——resolvers/domain_resolvers/）。

【定位（2026-12-29 用户裁定）：只做补充，不做闸门】
  - 解析出实体时**补充**进 effective_input（名称(代码)）供模型直接使用（字面全称标注、
    6 位码提取、名称模糊收敛）；
  - **不产生任何 `clarify_question`、不短路整轮执行**：
      ① 零命中（片段查不到任何标的）→ 静默跳过（不反问"简称写错"）；
      ② 多候选歧义（「分析平安」）→ 不猜首个、也不反问 → 该片段不注入实体；
    反例（已撤销）：2026-12-28 加的零命中澄清反问把问句碎片（「重新」「今天?」）当
    "简称写错"反问，qd_service 的 clarify 分支直接 return、0 次工具调用 ⇒ 整轮被误拦。
  - 是否追问用户由模型在对话里决定；解析器只负责"有把握就补代码"。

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

# 名称模糊搜索拉取上限：多候选时只做「精确同名唯一收敛」（见 resolve），
# 收敛不了就跳过该片段（2026-12-29 用户裁定：不做闸门、不反问、不猜首个）。
_NAME_SEARCH_LIMIT = 5

# 整词零命中时的前缀收缩兜底（实测缺口）：
#   "上海新阳76.8的本" 洗成 "上海新阳76.8" → 整词查 0 命中 → 静默 None；
#   "比亚迪该如何进攻和防守" 整词（全 CJK）→ 0 命中 → 同样 None。
# 取片段**开头连续汉字串**逐级右缩（只收「候选名 == 收缩词」的精确命中），
# 多候选一律继续缩。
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

    定位（2026-12-29 用户裁定）：**只做补充，不做闸门**——不产生 clarify_question、
    不短路整轮执行；无法唯一确定（多候选且无精确同名收敛）或零命中时，该片段静默
    跳过（不猜首个、不反问），已确定的其他实体照常补充。6 位代码天然唯一。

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
            """名称模糊搜索的候选列表（空=未匹配）。长度>1 时仅精确同名可收敛。"""
            # 精确同名优先：命中即唯一候选（避免 LIKE 按 symbol 截断漏掉精确项）
            if keyword and not keyword.isdigit():
                hit = _exact_name(keyword)
                if (isinstance(hit, dict) and hit.get("symbol")
                        and str(hit.get("status") or "active") == "active"):
                    return [{"code": hit.get("symbol"), "name": hit.get("name", "")}]
            try:
                rows = _resolve_async(keyword, limit=_NAME_SEARCH_LIMIT)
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
        # 库查询异常 = 基础设施故障：告警一次后静默跳过（resolver 只做补充、不做闸门，
        # 查询失败与查无此名对外同样不注入实体；区别只在 warning 日志可观测）。
        _warned = [False]

        def _mark_db_fail(where: str, err: Exception) -> None:
            if not _warned[0]:
                _warned[0] = True
                logger.warning("[StockResolver] 股票库查询失败（本轮跳过实体解析，fail-open）"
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
        # （否则片段里的数字会被当成标的候选）。
        if _looks_like_code_request(user_input):
            logger.info("[StockResolver] 代码类请求，跳过实体解析: %s",
                        str(user_input)[:60])
            return None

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
                    # 零命中：静默跳过（不反问、不猜——解析器只做补充）
                    continue
                if len(cands) > 1:
                    # 精确同名唯一收敛（如"万科A"这类完整名）；收敛不了 ⇒ 跳过该片段
                    # （不猜首个候选、也不反问——是否追问用户由对话层决定）
                    exact = [c for c in cands if c.get('name') == name]
                    if len(exact) != 1:
                        logger.debug("[StockResolver] '%s' 多候选无法收敛，跳过（不注入实体）",
                                     name)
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

        if not unique:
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
