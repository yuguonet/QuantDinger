# -*- coding: utf-8 -*-
"""时间实体解析器 v3（2026-09-12）：域特化 + 只做补充（不做拦截）。

域契约（用户裁定）：
  - domain="finance"：昨天/前天/前一天/明天/后天等相对日词一律按【交易日】口径。
  - domain="general"：自然日口径，不引入任何交易日语义。

【定位（2026-12-29 用户裁定）：与 stock.py 一样，只做补充，不做拦截】
  - 解析器只把相对日词**就地标注**进 effective_input（如「昨天(2026-12-14)」、
    非交易日的「今天(日期，非交易日；最近已收盘交易日=…)」），供模型直接使用；
  - **不产生 `clarify_question`、不短路整轮执行**：
      原先的「语义异常澄清」（finance 域行情语境下今天/明天/后天落在非交易日
      ⇒ 反问"查最近收盘日还是做开盘规划"，chat 阶段直接不进执行）已整体移除——
      非交易日信息改为**在时间词旁标注**（`_resolve_one` 的 today 分支），是否追问
      用户由模型在对话里决定。
  - 2026-12-09 用户拍板取消的「时间窗不明反问」维持取消（默认窗口 + 标注"可按需调整"）。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Optional

from .base import EntityResolver, ResolveResult

logger = logging.getLogger(__name__)

# 领域登记表（可扩展）
# 原实现在 resolve() 内直接判定 `self.domain == "finance"`，领域一多就
# 无处扩展。现改为查登记表：
#   entity_to_domain()           —— 实体类型 → 领域。chat 阶段先于 plan，拿不到
#                                   selected_domain，只能倒推领域。
#   trading_calendar_domains()   —— 使用【交易日】口径的领域。新增以交易日为一等
#                                   公民的领域时在 tools/<domain>/domain_meta.py
#                                   设 trading_calendar=True。
#   word_domain_hints()          —— 输入语汇 → 领域，用于"没有实体但语境明确"的兜底。
# 三表均已抽到 domain_registry / tools/<domain>/domain_meta.py，
# 核心不再写死 finance/stock。
from ..domain_registry import entity_to_domain as _entity_to_domain, trading_calendar_domains as _trading_calendar_domains, word_domain_hints as _word_domain_hints

_WEEKDAY_CN = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}

_PATTERNS = [
    (re.compile(r"[近这](\d+)\s*个?交易日内?(?:的)?(?:行情|走势|数据|资金|表现)?"), "recent_trade_days"),
    (re.compile(r"[近这](\d+)\s*天内?(?:的)?(?:行情|走势|数据|资金|表现)?"), "recent_days"),
    (re.compile(r"(\d+)\s*天前"), "days_ago"),
    (re.compile(r"(\d+)\s*天[之]?后"), "days_after"),
    (re.compile(r"([上本下])个?(?:星期|周)([一二三四五六日天])"), "weekday_rel"),
    (re.compile(r"(现在|当前|此刻)"), "now"),
    (re.compile(r"(今天|今日|当天)"), "today"),
    (re.compile(r"(前天)"), "dbd2"),
    (re.compile(r"(前一日|前一天)"), "prev_day"),
    (re.compile(r"(昨天|昨日)"), "yesterday"),
    (re.compile(r"(明天|明日)"), "tomorrow"),
    (re.compile(r"(后天)"), "after_tomorrow"),
    (re.compile(r"(?:星期|周)([一二三四五六日天])"), "weekday_abs"),
    (re.compile(r"(上周|本周|这周|下周)"), "week_rel"),
    (re.compile(r"(上个月|上月|本月|这个月|下个月|下月)"), "month_rel"),
    (re.compile(r"(最近|近期)"), "recent"),
    (re.compile(r"(上一?个?交易日|前一?个?交易日)"), "prev_trade_day"),
    (re.compile(r"(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}[日]?)"), "explicit_date"),
]

# 区间型词干：内联插入点 = 数字捕获组末尾 + 词干（保证不拆散「近5个交易日」这类词组）
_RANGE_STEMS = {
    "recent_trade_days": "个交易日",
    "recent_days": "天",
    "days_ago": "天前",
    "days_after": "天后",
}

def _cal():
    from app.utils import trading_calendar
    return trading_calendar


def _shift_trade(base: str, n: int, future: bool = False) -> str:
    cal = _cal()
    try:
        return cal.next_trading_day(base, n) if future else cal.prev_trading_day(base, n)
    except Exception:
        dt = datetime.strptime(base, "%Y-%m-%d")
        step = timedelta(days=max(1, round(n * 1.4)))
        return (dt + step if future else dt - step).strftime("%Y-%m-%d")


def _next_weekday_after(base: str, wd: int) -> str:
    dt = datetime.strptime(base, "%Y-%m-%d")
    delta = (wd - dt.weekday()) % 7 or 7
    return (dt + timedelta(days=delta)).strftime("%Y-%m-%d")

class TimeResolver(EntityResolver):
    """时间实体解析器（域特化 + 语义异常打回）。"""

    def __init__(self, domain: str = "", entity_type: str = "",
                 now: Optional[datetime] = None):
        """domain 显式给定优先；未给定则由 entity_type 推导（entity_to_domain）。

        chat 阶段（实体解析）先于 plan，拿不到 selected_domain，所以调用方通常
        只能传 entity_type；显式 domain 供已持有领域信息的调用方使用。
        """
        # 领域优先级：显式 domain > 实体类型倒推 > resolve() 内按输入语汇倒推。
        # 此处不再直接落到 "general"——否则无法区分"显式 general"与"未知"。
        self._domain_explicit = bool(domain)
        self.domain = domain or _entity_to_domain(entity_type or "")
        self._now = now

    def _today(self) -> str:
        return (self._now or datetime.now()).strftime("%Y-%m-%d")

    def _finish(self, today: str) -> str:
        try:
            ref = (self._now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
            return _cal().last_finish_trading_day(ref)
        except Exception:
            return today

    # _detect_anomaly / _clarify 已于 2026-12-29 按用户裁定移除（time.py 只做补充、
    # 不做拦截）：非交易日不再反问，改为在时间词旁标注（见 _resolve_one 的 today 分支
    # 与下方"无时间词"锚点）。

    # _vague_window_question 已于 2026-12-09 取消（用户拍板：整个窗口周期不做校验，
    # 默认窗口 + 标注"可按需调整"，不再反问）。原实现（含放行正则/5-10-20-60 反问）一并移除。

    def _infer_domain(self, user_input: str) -> str:
        """领域倒推（chat 先于 plan、拿不到 selected_domain）。

        优先级：显式 domain > 实体类型倒推（entity_to_domain）> 输入语汇倒推
        （word_domain_hints）> general。三者都是登记表——新增领域只加 domain_meta、不改逻辑。
        """
        if self._domain_explicit or self.domain:
            return self.domain
        for _rx, _dom in _word_domain_hints():
            if _rx.search(user_input):
                return _dom
        return "general"

    def resolve(self, user_input: str) -> Optional[ResolveResult]:
        # 领域先倒推，再查登记表判定是否走交易日口径（两者均可扩展）
        domain = self._infer_domain(user_input)
        calendar_aware = domain in _trading_calendar_domains()
        today = self._today()
        finish = self._finish(today) if calendar_aware else today

        # 2026-12-29 用户裁定：只做补充、不做拦截——原「语义异常澄清」（非交易日反问）
        # 已移除；非交易日信息改由下方时间词内联标注承载（_resolve_one 的 today 分支）。
        # （时间窗不明反问已于 2026-12-09 取消：窗口周期不做校验，默认窗口 + 标注。）

        edits: list = []      # (start, end, inline_text) —— 就地内联标注
        seen = set()
        for pattern, kind in _PATTERNS:
            m = pattern.search(user_input)
            if not m or kind in seen:
                continue
            seen.add(kind)
            try:
                out = self._resolve_one(kind, m, today, finish, calendar_aware, user_input)
            except Exception as e:
                logger.debug("[TimeResolver] %s 解析失败: %s", kind, e)
                continue
            if not out:
                continue
            inline = out                      # 统一返回内联文本
            if inline:
                # 内联点钉在**时间词本身**的末尾：
                #   单日期型（今天/昨天/现在…）捕获组即整词 → m.end(1)；
                #   区间型捕获组是数字（近5…），须补上词干（个交易日/天/周/月）→ m.end(1)+词干长；
                #   二者都不含正则可选尾缀（如「的行情」）——否则日期被插到谓语后面拆散句意。
                _stem = _RANGE_STEMS.get(kind, "")
                if _stem:
                    # 区间型（近5个交易日 / 3天前）：捕获组是数字，补上词干长度
                    _word_end = m.end(1) + len(_stem)
                elif m.groups():
                    # 多捕获组型（如「上周三」= 组1「上」+ 组2「周三」）：
                    # 钉在**最后一个非空组**的末尾。用 m.end(1) 会插成
                    # 「上()周三」——把时间词拆散且日期与词不对应。
                    _gi = max(i for i in range(1, m.re.groups + 1)
                              if m.group(i) is not None)
                    _word_end = m.end(_gi)
                else:
                    _word_end = m.end()
                # 重叠去重：同一段文字常被多个 pattern 命中（「上周三」同时命中
                # weekday_rel 与 weekday_abs），只保留首个（_PATTERNS 顺序即优先级），
                # 否则同一处叠两个日期 → effective_input 被污染。
                if any(m.start() < e and _word_end > s for s, e, _ in edits):
                    continue
                edits.append((m.start(), _word_end, inline))

        # 就地内联（用户定格式）：日期钉在**原文的时间词上**，
        # 形如 昨天() / 现在( 13:50:00) / 近5个交易日(~)。
        # 不再追加任何尾部说明块——【时间】尾巴喧宾夺主，且盘中把 agent 引向昨日数据。
        annotated = user_input
        for start, end, inline in sorted(edits, key=lambda x: x[0], reverse=True):
            if 0 <= start < end <= len(annotated):
                annotated = f"{annotated[:end]}({inline}){annotated[end:]}"

        if calendar_aware and "today" not in seen and "now" not in seen:
            # 金融域常驻锚点（用户定格式）：原文无任何时间词时补一个
            # `今天(日期)`，简洁不喧宾夺主。仅非交易日时附注最近已收盘交易日——
            # 盘中注入"最近已收盘=昨天"会误导 agent 弃实时取昨日（用户实测"无所适从"）。
            try:
                _is_td = _cal().is_trading_day(today)
            except Exception:
                _is_td = False
            if _is_td:
                annotated = f"{annotated} 今天({today})"
            else:
                annotated = f"{annotated} 今天({today}，非交易日；最近已收盘交易日={finish})"

        if annotated == user_input:
            return None

        expanded = annotated
        return ResolveResult(entities=[], entity_code="", entity_name="",
                             entity_type="time", effective_input=expanded)

    def _resolve_one(self, kind: str, m: re.Match, today: str, finish: str,
                     calendar_aware: bool, user_input: str = "") -> Optional[str]:
        """返回**内联标注文本**（2026-09-15 用户定格式）。

        格式契约：内联文本拼在原文时间词后面，形如——
          昨天 → `昨天(2026-09-14)`；前天 → `前天(2026-09-12)`
          现在 → `现在(2026-09-15 13:50:00)`（带时分秒）
          今天 → `今天(2026-09-15)`；交易日历史词注明上一交易日口径
          区间 → `近5个交易日(2026-09-08~2026-09-14)`
        解析失败返回 None（不标注）。旧版只内联单日期、区间走尾部【时间】块；
        尾部块喧宾夺主且盘中误导，已按用户裁定整体废除。
        """
        cal = _cal()
        g = m.group(1) if m.groups() else ""
        dt_today = datetime.strptime(today, "%Y-%m-%d")

        if kind == "now":
            ts = (self._now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
            return ts

        if kind == "yesterday" or kind == "prev_day":
            if calendar_aware:
                d = _shift_trade(today, 1)
                return d
            return (dt_today - timedelta(days=1)).strftime("%Y-%m-%d")

        if kind == "dbd2":
            if calendar_aware:
                return _shift_trade(today, 2)
            return (dt_today - timedelta(days=2)).strftime("%Y-%m-%d")

        if kind == "tomorrow":
            if calendar_aware:
                return _shift_trade(today, 1, future=True)
            return (dt_today + timedelta(days=1)).strftime("%Y-%m-%d")

        if kind == "after_tomorrow":
            if calendar_aware:
                return _shift_trade(today, 2, future=True)
            return (dt_today + timedelta(days=2)).strftime("%Y-%m-%d")

        if kind == "today":
            if calendar_aware and not cal.is_trading_day(today):
                return f"{today}，非交易日；最近已收盘交易日={finish}"
            return today

        if kind == "prev_trade_day":
            return finish

        # 区间型：内联为 起~止（起同样内联）
        if kind == "recent":
            if calendar_aware:
                d5 = _shift_trade(finish, 4)
                return f"{d5}~{finish}，近5个交易日"
            d7 = (dt_today - timedelta(days=7)).strftime("%Y-%m-%d")
            return f"{d7}~{today}，近7天"

        if kind == "recent_trade_days":
            n = max(1, min(60, int(g)))
            if calendar_aware:
                d_start = _shift_trade(finish, n - 1)
                return f"{d_start}~{finish}"
            d_start = (dt_today - timedelta(days=max(1, round(n * 7 / 5)) - 1)).strftime("%Y-%m-%d")
            return f"{d_start}~{today}，按自然日估算"

        if kind == "recent_days":
            n = max(1, min(90, int(g)))
            d_start = (dt_today - timedelta(days=n - 1)).strftime("%Y-%m-%d")
            return f"{d_start}~{today}"

        # 单一日期型
        if kind == "days_ago":
            n = max(1, int(g))
            if calendar_aware:
                return _shift_trade(today, n)
            return (dt_today - timedelta(days=n)).strftime("%Y-%m-%d")

        if kind == "days_after":
            n = max(1, int(g))
            if calendar_aware:
                return _shift_trade(today, n, future=True)
            return (dt_today + timedelta(days=n)).strftime("%Y-%m-%d")

        if kind == "weekday_rel":
            rel, wd_char = m.group(1), m.group(2)
            wd = _WEEKDAY_CN.get(wd_char, 0)
            if rel == "上":
                last_mon = dt_today - timedelta(days=dt_today.weekday() + 7)
                return _next_weekday_after((last_mon - timedelta(days=1)).strftime("%Y-%m-%d"), wd)
            if rel == "下":
                next_mon = dt_today - timedelta(days=dt_today.weekday()) + timedelta(days=7)
                return _next_weekday_after((next_mon - timedelta(days=1)).strftime("%Y-%m-%d"), wd)
            # rel == "本"：本周内的那个 X（可能已过也可能未到）。旧式
            # `(wd - today.weekday()) % 7` 恒向前取——周四问"本周三"会算成下周三，
            # 分析窗口整体推后一周且无澄清（P1-4，2026-12-19）。
            monday = dt_today - timedelta(days=dt_today.weekday())
            return (monday + timedelta(days=wd)).strftime("%Y-%m-%d")

        if kind == "weekday_abs":
            wd = _WEEKDAY_CN.get(g, 0)
            return _next_weekday_after(today, wd)

        if kind == "week_rel":
            s = g
            monday = dt_today - timedelta(days=dt_today.weekday())
            if s.startswith("上"):
                ws = (monday - timedelta(days=7)).strftime("%Y-%m-%d")
                we = (monday - timedelta(days=1)).strftime("%Y-%m-%d")
            elif s.startswith("下"):
                ws = (monday + timedelta(days=7)).strftime("%Y-%m-%d")
                we = (monday + timedelta(days=13)).strftime("%Y-%m-%d")
            else:
                ws = monday.strftime("%Y-%m-%d")
                we = (monday + timedelta(days=6)).strftime("%Y-%m-%d")
            if calendar_aware:
                return f"{ws}~{we}（交易日 {cal.trade_date_range(ws, we)}）"
            return f"{ws}~{we}"

        if kind == "month_rel":
            s = g
            first = dt_today.replace(day=1)
            if "上" in s:
                last_prev = first - timedelta(days=1)
                first = last_prev.replace(day=1)
                end = last_prev.strftime("%Y-%m-%d")
            elif "下" in s:
                nm = (first + timedelta(days=32)).replace(day=1)
                first = nm
                end = ((nm + timedelta(days=32)).replace(day=1) - timedelta(days=1)).strftime("%Y-%m-%d")
            else:
                end = today
            return f"{first.strftime('%Y-%m-%d')}~{end}"

        if kind == "explicit_date":
            s = re.sub(r"[年月]", "-", g).replace("日", "").replace("/", "-")
            try:
                datetime.strptime(s, "%Y-%m-%d")
            except ValueError:
                return None
            # 用户已写明确日期 → 原样即契约，不再重复内联同一日期。
            # user_input 必须由调用方传入（此前此处引用的裸名 user_input
            # 不在本函数作用域内 → NameError，被 resolve() 的 except 吞成
            # debug 日志 → 显式日期永远走不到这一行）。
            return None if s in user_input else s
        return None
