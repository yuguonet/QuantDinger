"""
龙虎榜 / 涨跌停池 / 炸板池 — 统一数据层

4 个核心接口:
  - get_dragon_tiger(start_date, end_date)  龙虎榜
  - get_zt_pool(trade_date)                 涨停池
  - get_dt_pool(trade_date)                 跌停池
  - get_broken_board(trade_date)            炸板池

数据源: 一律经 app/data_sources 层，本文件不再直连远端。
  - 涨停/跌停/炸板池：cn_stock_ext.limit_pool(<kind>, trade_date=) —— 本地库(cnd_limit_pool_list)
    优先、命中即零外网；未命中回退 coord_pool 并收盘后回填。**与 market-screener / stock_rank
    同一单一真源**（2026-12-14 根治：旧实现直连 coord_pool，被 provider_pool/zzshare 的
    limit_up_pool 坏源污染成 581 行 change_percent=0）。
  - 龙虎榜：coord_pool("dragon_tiger")           → provider_pool/akshare（+ 东财搜索补位，待补 provider）
  - 热榜：coord_pool("hot_rank")                  → provider_pool/sina + akshare
  本文件只剩内存缓存与对外只读接口；取数/选源/熔断全在 data_sources 层。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List

from app.utils.logger import get_logger

logger = get_logger(__name__)


# ══════════════════════════════════════════════════════════════
#  HTTP 东财搜索 — 主数据源 (正本: eastmoney_search.py)
# ══════════════════════════════════════════════════════════════
# ⚠ 待补 provider（2026-10-28 登记，勿误删）：
#   本函数是 coord_pool."dragon_tiger" 尚未覆盖的**独立真源**（coord 现仅 akshare）。
#   收敛顺序固定为：先在 provider_pool/ 新增东财搜索 provider（成为 dragon_tiger 的
#   第 N 个源）→ 逐键对拍 → **再**删本处自拉。在此之前**保留**，且不得在其上再叠源。
#   依据：docs/数据源外围收敛改造方案_20261028.md §1.5 结论 B。

def _em_search(keyword: str, page_size: int = 200) -> List[Dict[str, Any]]:
    """调东财智能选股搜索，返回股票列表（失败返回空列表）"""
    from app.market_cn.eastmoney_search import search_stocks
    try:
        raw = search_stocks(keyword=keyword, page_size=page_size)
        return raw.get("stocks", []) if raw.get("code") == 1 else []
    except Exception as e:
        logger.warning("[东财搜索] '%s' 失败: %s", keyword, e)
        return []


# ══════════════════════════════════════════════════════════════
#  统一接口 — HTTP 优先，AkShare 兜底
# ══════════════════════════════════════════════════════════════

def get_dragon_tiger(start_date: str = "", end_date: str = "") -> List[Dict[str, Any]]:
    """获取龙虎榜数据（只读: 返回缓存，不触发拉取）

    缓存存于 app/data_sources/dragon_tiger_local（2026-10-28 下沉），正向读取。
    """
    from app.data_sources.dragon_tiger_local import get_cached_dragon_tiger
    cached = get_cached_dragon_tiger()
    if cached is not None:
        return cached
    return []


def get_zt_pool(trade_date: str = "") -> List[Dict[str, Any]]:
    """获取涨停池。

    ⚠ 2026-09-30 修正：旧实现忽略 trade_date、任何日期都返回当日实时快照——
    fetch_recent_zt_pools(8) 会把今天这份池子当成 8 天记录（伪造历史日期维度）。
    现：历史日期 → coord_pool 按日拉取；当日 → 内存池（scheduler 刷新，零网络）。

    ⚠ 2026-10-31 再修正：当日分支只认**进程内存** `_rt_zt_pool`，而它只在
    scheduler 所在进程被 refresh_zt_pool 填充 ⇒ 任何其它进程（技能子进程、
    手工脚本）拿到的恒为 []，调用方把 [] 读成「今日无涨停」——结构性误判，
    不是"没热"。现：内存池未热则**现拉一次并回填**（该请求本就是当日池的唯一
    真源），拉不到才返回 []。

    Returns:
        list[dict]: 涨停池行（含 stock_code/stock_name/price/change_percent/
        zt_time/turnover_rate/amount/continuous_zt_days/seal_amount/reason）；无数据 []。
    """
    global _rt_zt_pool
    _day = (trade_date or "").strip()
    _today = datetime.now().strftime("%Y-%m-%d")
    if _day and _day != _today:
        return _fetch_pool_by_date("limit_up_pool", _day)
    if _rt_zt_pool is None:
        _rt_zt_pool = _fetch_today_pool("limit_up_pool", _today, _fetch_zt_pool)
    return _rt_zt_pool


def get_dt_pool(trade_date: str = "") -> List[Dict[str, Any]]:
    """获取跌停池（日期语义同 get_zt_pool：历史按日拉取，当日走缓存/现拉）。

    Returns:
        list[dict]: 跌停池行（键同涨停池）；无数据 []。
    """
    global _rt_dt_pool
    _day = (trade_date or "").strip()
    _today = datetime.now().strftime("%Y-%m-%d")
    if _day and _day != _today:
        return _fetch_pool_by_date("limit_down_pool", _day)
    if _rt_dt_pool is None:
        _rt_dt_pool = _fetch_today_pool("limit_down_pool", _today, _fetch_dt_pool)
    return _rt_dt_pool


def get_broken_board(trade_date: str = "") -> List[Dict[str, Any]]:
    """获取炸板池（日期语义同 get_zt_pool：历史按日拉取，当日走缓存/现拉）。

    Returns:
        list[dict]: 炸板池行（键同涨停池）；无数据 []。
    """
    global _rt_broken_board
    _day = (trade_date or "").strip()
    _today = datetime.now().strftime("%Y-%m-%d")
    if _day and _day != _today:
        return _fetch_pool_by_date("broken_board_pool", _day)
    if _rt_broken_board is None:
        _rt_broken_board = _fetch_today_pool("broken_board_pool", _today,
                                             _fetch_broken_board)
    return _rt_broken_board


def get_hot_rank() -> List[Dict[str, Any]]:
    """获取热榜（只读: 返回缓存，不触发拉取）"""
    if _rt_hot_rank is not None:
        return _rt_hot_rank
    return []


# ═══ 内存缓存 + refresh（scheduler 调用）═══

# 2026-10-28 正向化：龙虎榜缓存所有权已下沉至 app/data_sources/dragon_tiger_local.py
# （起因：cn_stock_putdb 落库后要刷新缓存 ⇒ 反依赖 market_cn.dragon_limit）。
# 读写一律经 dragon_tiger_local 的 get/set，本模块不再持有该全局。
# zt/dt/broken/hot 四个池的缓存无跨层消费者，保留在本模块，不做过度移植。
_rt_zt_pool = None
_rt_dt_pool = None
_rt_broken_board = None
_rt_hot_rank = None

def _fetch_dragon_tiger() -> List[Dict[str, Any]]:
    """拉取龙虎榜数据（2026-10-26 Phase C: 改走 coord_pool 多源调度）"""
    from app.data_sources.coord_pool import coordinate
    out = coordinate("dragon_tiger")
    if out.get("ok") and out.get("data", {}).get("rows"):
        rows = out["data"]["rows"]
        logger.info("[coord_pool] dragon_tiger: %d stocks (source=%s)", len(rows), out.get("source", ""))
        return rows
    logger.warning("[coord_pool] dragon_tiger: 所有数据源均无结果 (%s)", out.get("error", ""))
    return []


def _fetch_zt_pool() -> List[Dict[str, Any]]:
    """拉取涨停池（走 cn_stock_ext.limit_pool，本地库优先，与 stock_rank/market-screener 同源）。

    旧实现直连 coord_pool，被 provider_pool/zzshare 的 limit_up_pool 坏源污染（581 行
    change_percent=0，行集远超真实涨停）。cn_stock_ext.limit_pool 本地库命中即零外网，
    未命中回退 coord 并收盘回填；失败抛错则本处 fail-soft 记警告返回 []（不静默当无票）。
    """
    from app.data_sources.cn_stock_ext import limit_pool
    try:
        rows = limit_pool("limit_up_pool")
    except Exception as e:
        logger.warning("[cn_stock_ext] limit_up_pool 取数失败: %s", e)
        return []
    logger.info("[cn_stock_ext] limit_up_pool: %d stocks", len(rows))
    return rows


def _fetch_dt_pool() -> List[Dict[str, Any]]:
    """拉取跌停池（走 cn_stock_ext.limit_pool，本地库优先）"""
    from app.data_sources.cn_stock_ext import limit_pool
    try:
        rows = limit_pool("limit_down_pool")
    except Exception as e:
        logger.warning("[cn_stock_ext] limit_down_pool 取数失败: %s", e)
        return []
    logger.info("[cn_stock_ext] limit_down_pool: %d stocks", len(rows))
    return rows


def _fetch_broken_board() -> List[Dict[str, Any]]:
    """拉取炸板池（走 cn_stock_ext.limit_pool，本地库优先）"""
    from app.data_sources.cn_stock_ext import limit_pool
    try:
        rows = limit_pool("broken_board_pool")
    except Exception as e:
        logger.warning("[cn_stock_ext] broken_board_pool 取数失败: %s", e)
        return []
    logger.info("[cn_stock_ext] broken_board_pool: %d stocks", len(rows))
    return rows


def _fetch_pool_by_date(kind: str, trade_date: str) -> List[Dict[str, Any]]:
    """按日拉取三条池 —— 走 cn_stock_ext.limit_pool（本地库优先，单一真源）。

    2026-12-14 根治：旧实现直连 coord_pool，limit_up_pool 被 zzshare 坏源污染成
    581 行 change_percent=0。cn_stock_ext.limit_pool 本地库(cnd_limit_pool_list)命中
    即零外网；未命中回退远端并（day<=收盘锚点时）回填。失败抛错则本处 fail-soft
    记警告返回 []，保持本模块对外 list[dict] 契约（不静默当无票）。

    Returns:
        list[dict]: 池行（stock_code/stock_name/trade_date/price/change_percent/
        continuous_zt_days/zt_time/break_time/seal_amount/turnover_rate/volume/
        amount/sector/reason/open_count）；该日确实无票 []。
    """
    from app.data_sources.cn_stock_ext import limit_pool
    try:
        rows = limit_pool(kind, trade_date=trade_date)
    except Exception as e:
        logger.warning("[cn_stock_ext] %s %s 取数失败: %s", kind, trade_date, e)
        return []
    if rows:
        logger.info("[cn_stock_ext] %s %s: %d stocks", kind, trade_date, len(rows))
    else:
        logger.info("[cn_stock_ext] %s %s: 无票", kind, trade_date)
    return rows


def _fetch_today_pool(kind: str, today: str, fetch_realtime) -> List[Dict[str, Any]]:
    """当日池取数（2026-10-31）：盘中走实时接口，已收盘/未开盘走按日接口。

    为什么必须分两种：实时接口（`coordinate(kind)` 不带 trade_date）是盘中唯一
    能给出**此刻**封板结构的源，scheduler 反复刷的就是它；按日接口
    （`coordinate(kind, trade_date=...)`）读的是当日固化后的榜单，盘中此刻
    尚未产出，硬查只会拿到空。收盘后反过来：实时快照已不再更新，按日才是真值。

    日历不可用 ⇒ 走按日（行为可预测，与历史日同源），并如实告警，不猜时段。
    """
    try:
        from app.utils.trading_calendar import is_in_quote_session
        intraday = is_in_quote_session()
    except Exception as e:
        logger.warning("[coord_pool] %s 当日: 报价时段判定不可用(%s)，改走按日路径",
                       kind, e)
        intraday = False
    if intraday:
        return fetch_realtime()
    return _fetch_pool_by_date(kind, today)


def _fetch_hot_rank() -> List[Dict[str, Any]]:
    """拉取热榜数据（Phase C: 改走 coord_pool）"""
    from app.data_sources.coord_pool import coordinate
    out = coordinate("hot_rank")
    if out.get("ok") and out.get("data", {}).get("rows"):
        rows = out["data"]["rows"]
        logger.info("[coord_pool] hot_rank: %d stocks (source=%s)", len(rows), out.get("source", ""))
        return rows
    logger.warning("[coord_pool] hot_rank: 所有数据源均无结果 (%s)", out.get("error", ""))
    return []


def refresh_dragon_tiger():
    """拉取远端龙虎榜并写入内存缓存（缓存在 dragon_tiger_local，正向写入）"""
    try:
        from app.data_sources.dragon_tiger_local import set_cached_dragon_tiger
        set_cached_dragon_tiger(_fetch_dragon_tiger())
    except Exception as e:
        logger.warning("[refresh] refresh_dragon_tiger 失败: %s", e)


# load_dragon_tiger_from_db 已下沉至 app/data_sources/dragon_tiger_local.py（2026-10-28）。
# 此处 re-export 仅为保持对外 API 不变（调用方 cn_stock_putdb 已改调新位置）。
from app.data_sources.dragon_tiger_local import (  # noqa: E402,F401  (对外 re-export)
    load_dragon_tiger_from_db,
)

def load_hot_rank_from_db(trade_date: str = ""):
    """从 CNStock_db 加载热榜数据到缓存"""
    global _rt_hot_rank
    try:
        from app.data_sources.dragon_tiger_local import query_hot_rank
        data = query_hot_rank(trade_date=trade_date)
        if data:
            _rt_hot_rank = data
            logger.info("[db] 热榜从DB加载: %d 条", len(data))
    except Exception as e:
        logger.warning("[db] 从DB加载热榜失败: %s", e)

def refresh_zt_pool():
    global _rt_zt_pool
    try:
        _rt_zt_pool = _fetch_zt_pool()
    except Exception as e:
        logger.warning("[refresh] refresh_zt_pool 失败: %s", e)

def refresh_dt_pool():
    global _rt_dt_pool
    try:
        _rt_dt_pool = _fetch_dt_pool()
    except Exception as e:
        logger.warning("[refresh] refresh_dt_pool 失败: %s", e)

def refresh_broken_board():
    global _rt_broken_board
    try:
        _rt_broken_board = _fetch_broken_board()
    except Exception as e:
        logger.warning("[refresh] refresh_broken_board 失败: %s", e)

def refresh_hot_rank():
    global _rt_hot_rank
    try:
        _rt_hot_rank = _fetch_hot_rank()
    except Exception as e:
        logger.warning("[refresh] refresh_hot_rank 失败: %s", e)

