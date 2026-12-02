# -*- coding: utf-8 -*-
"""
zzshare（自在量化）数据源 Provider — 基本面/基础信息族（stock_basic / trading_calendar）

SDK 来源: https://github.com/zzquant/zzshare ；安装: pip install zzshare
Token:    环境变量 ZZSHARE_TOKEN（SDK 自动读取），未设置则匿名（限频较低）。

━━━ 1. stock_basic（股票清单）━━━
  调用: api.stock_basic()（Tushare 兼容封装，内部遍历 SS/KSH/SZ/GEM/BJ 五个交易所）
  返回列（README 文档）: ts_code, symbol, name, area, industry, fullname, enname,
    cnspell, market, exchange, curr_type, list_status, list_date, delist_date, is_hs
  本 Provider 只取 symbol(6位代码) + name(简称)，经 build_stock_basic_row()
    对齐库表 stock_basic_info 的 9 列业务契约（与 akshare/sina 源同构）。
  注意: 该封装返回的 area/industry/list_date 等列为空串（上游 v3/open/stocks/list
    不提供），由 build_stock_basic_row 取 DDL 默认值 —— 落库侧 COALESCE 不会冲掉
    库内已补充的详情。

━━━ 2. trading_calendar（交易日历）━━━
  调用: api.trade_days(day_start, day_end, days)
  返回: ["2026-11-20", "2026-11-23", ...]（纯日期串列表，仅交易日）
  2026-12-02 实测: 不传参返回最近 20 个交易日；days=N 返回最近 N 个；
    day_start/day_end 区间查询可用。
  契约对齐: {"rows": [{"date": "YYYY-MM-DD", "is_trading_day": True}, ...]}
    （与 provider_basic/akshare 同构）。全量日历按年分段拉取后合并，
    上游区间上限未文档化，分段可避免单请求过大被截。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from app.data_sources.normalizer import build_stock_basic_row
from app.utils.logger import get_logger

logger = get_logger(__name__)

_TZ_CN = timezone(timedelta(hours=8))

# 交易日历按年分段拉取的起点（上交所 1990-12-19 开市；上游支持 2005 至今为主，
# 更早年份返回空段直接跳过，不报错 —— 上游覆盖边界见 AGENT_GUIDE「数据语义」）。
_CAL_START_YEAR = 1990


def _get_api(timeout: float = 10.0):
    """线程本地 zzshare DataApi（懒加载；细节见 provider/zzshare.py 同名函数）。"""
    import threading
    tl = getattr(_get_api, "_tl", None)
    if tl is None:
        tl = threading.local()
        _get_api._tl = tl
    api = getattr(tl, "api", None)
    if api is None:
        try:
            from zzshare.client import DataApi
        except ImportError as e:
            raise RuntimeError("zzshare 未安装（pip install zzshare）: %s" % e) from e
        api = DataApi(timeout=timeout, max_retries=0)
        tl.api = api
    try:
        api.timeout = float(timeout)
    except (TypeError, ValueError):
        pass
    return api


def fetch_stock_basic() -> Dict[str, Any]:
    """A股代码-名称清单（stock_basic）→ {"rows": [build_stock_basic_row, ...]}"""
    api = _get_api()
    df = api.stock_basic()
    if df is None or getattr(df, "empty", True):
        raise RuntimeError("zzshare stock_basic 返回空")

    out = []
    for r in df.to_dict("records"):
        code = str(r.get("symbol") or "").strip()
        name = str(r.get("name") or "").strip()
        if len(code) == 6 and code.isdigit():
            out.append(build_stock_basic_row(code, name))
    if not out:
        raise RuntimeError("zzshare stock_basic 解析后为空")
    return {"rows": out}


def fetch_trading_calendar() -> Dict[str, Any]:
    """交易日历（trade_days）→ {"rows": [{"date", "is_trading_day"}, ...]}。

    按年分段拉取合并；空结果一律 raise（is_rows 对空 list 判 True，
    返回空信封会挡死同族后续源 —— 约定同 provider_basic/akshare）。
    """
    api = _get_api()
    today = datetime.now(_TZ_CN)
    rows: List[Dict[str, Any]] = []
    seen = set()
    for year in range(_CAL_START_YEAR, today.year + 2):
        try:
            days = api.trade_days(
                day_start="%d0101" % year,
                day_end="%d1231" % year,
            )
        except Exception as e:
            logger.warning("[zzshare] trading_calendar %d 年分段失败: %s", year, e)
            continue
        for d in days or []:
            ds = str(d).strip()[:10]
            if ds and ds not in seen:
                seen.add(ds)
                rows.append({"date": ds, "is_trading_day": True})

    if not rows:
        raise ValueError("zzshare 交易日历解析后为空")
    rows.sort(key=lambda r: r["date"])
    return {"rows": rows}


from app.data_sources.provider_basic import register  # noqa: E402


@register
class ZzshareBasicProvider:
    name = "zzshare"
    priority = 30          # 位于 sina(10)/cninfo(15) 之后、akshare(50) 之前
    markets = {"CNStock"}
    capabilities = {
        "stock_basic": lambda **kw: fetch_stock_basic(),
        "trading_calendar": lambda **kw: fetch_trading_calendar(),
    }

    def fetch(self, kind: str, **params) -> Dict[str, Any]:
        fn = self.capabilities.get(kind)
        if fn is None:
            from app.data_sources.dispatch import NotSupported
            return NotSupported(kind)
        return fn(**params)
