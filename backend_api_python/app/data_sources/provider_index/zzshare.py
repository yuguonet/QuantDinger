# -*- coding: utf-8 -*-
"""
zzshare（自在量化）数据源 Provider — 指数族（sector_list / sector_stocks）

SDK 来源: https://github.com/zzquant/zzshare ；安装: pip install zzshare
Token:    环境变量 ZZSHARE_TOKEN（SDK 自动读取），未设置则匿名（限频较低）。

━━━ 接口与字段映射核对状态（重要）━━━
  sentiment_kline ← market_sentiment(date1, date2)
                    ✅ 2026-12-02 实测采样核对（modal_id/date/p_open/p_close/
                    p_high/p_low/p_close_pre1d 七字段确认；date 为 YYYYMMDD）
  sector_list   ← plates_rank(plate_type, date1, limit)
                  ⚠️ 上游字段名未实测采到（2026-12-02 采样时端点持续超时，见
                  provider_pool/zzshare.py 文件头背景）；映射按本 SDK 已确认
                  命名风格（plate_code/plate_name/last_pct/last_price...）+
                  Tushare 兼容名 + 中文别名 三系容错，缺失字段诚实置空/0。
  sector_stocks ← market_plate_stocks(plate_type, plate_code, date1, limit)
                  ⚠️ 同上。is_real=0 显式传入（AGENT_GUIDE: 历史排名日期下
                  is_real=1 会补取当前行情，实时价格/涨幅不得用于历史回测）。

  **接入后请先跑 `python scripts/verify_zzshare_fields.py` 核对实际字段名**，
  若与容错映射不符，只需改本文件的 _pick() 别名表。

板块类型映射（与 zzshare 文档一致）:
  14=行业(同花顺) / 15=概念 / 17=题材；24=同花顺行业 / 25=同花顺概念。
  契约 board_type: industry→14, concept→15, **theme→17（题材，zzshare 强项，
  2026-12-02 补映射）**；area→不支持（zzshare 无地域板块，返回 ValueError
  由 dispatch 切换其他源）。
  board_code 反推 plate_type 启发式（据 SDK 测试用例两组样本: 801070/801660 配
  plate_type=17 题材，881155 配 plate_type=14 行业）: "88" 开头→14，其余→17。
  ⚠️ 启发式可被显式 plate_type 参数覆盖（sector_stocks 契约未给 plate_type，
  故按启发式走）。

单位注意:
  - amount: 元（zzshare README 明示口径的接口透传；未知接口不臆测换算）
  - turnover(换手率): %，直接透传
  - 价格: 元

复权: 板块排名/成分股为当日快照，不涉及 K 线复权。
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from app.utils.logger import get_logger

logger = get_logger(__name__)

_TZ_CN = timezone(timedelta(hours=8))

#: 契约 board_type → zzshare plate_type
_PLATE_TYPE = {"industry": 14, "concept": 15, "theme": 17}

# ================================================================
# SDK 客户端（懒加载 + 线程本地，细节见 provider/zzshare.py）
# ================================================================

_thread_local = threading.local()


def _get_api(timeout: float = 10.0):
    api = getattr(_thread_local, "api", None)
    if api is None:
        try:
            from zzshare.client import DataApi
        except ImportError as e:
            raise RuntimeError("zzshare 未安装（pip install zzshare）: %s" % e) from e
        api = DataApi(timeout=timeout, max_retries=0)
        _thread_local.api = api
    try:
        api.timeout = float(timeout)
    except (TypeError, ValueError):
        pass
    return api


# ================================================================
# 字段映射小工具（与 provider_pool/zzshare.py 同语义）
# ================================================================

def _pick(row: Dict[str, Any], *names: str, default: Any = "") -> Any:
    for n in names:
        v = row.get(n)
        if v is not None and v != "":
            return v
    return default


def _sf(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _ss(v: Any, default: str = "") -> str:
    return str(v).strip() if v is not None else default


def _date10(v: Any, fallback: str = "") -> str:
    """日期归一 'YYYY-MM-DD'（兼容 YYYYMMDD / YYYY/MM/DD，同 provider_pool 版）。"""
    s = _ss(v)[:10].replace("/", "-")
    if len(s) == 8 and s.isdigit():
        return "%s-%s-%s" % (s[:4], s[4:6], s[6:8])
    return s or fallback


def _as_list(data: Any) -> List[Dict[str, Any]]:
    if data is None:
        return []
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        lst = data.get("list") or data.get("rows") or []
        return [r for r in lst if isinstance(r, dict)]
    if hasattr(data, "to_dict"):
        return [r for r in data.to_dict("records") if isinstance(r, dict)]
    return []


def _infer_plate_type(board_code: str) -> int:
    """board_code → plate_type（启发式，见文件头；"88" 开头→行业 14，其余→题材 17）。"""
    return 14 if str(board_code or "").strip().startswith("88") else 17


def _today() -> str:
    return datetime.now(_TZ_CN).strftime("%Y%m%d")


# ================================================================
# 取数函数 —— 失败即抛（dispatch 约定），空 rows 是合法成功
# ================================================================

def fetch_sentiment_kline(start_date: str = "", end_date: str = "") -> Dict[str, Any]:
    """综合市场情绪K线（market_sentiment）→ {"rows": [{date, open, close, high, low,
    pre_close, modal_id}], "total"}。

    字段映射 ✅ 已实测核对（2026-12-02）: 上游行 = {modal_id, date(YYYYMMDD),
    p_open, p_close, p_high, p_low, p_close_pre1d} —— 情绪指数的 OHLC K线。
    与 emotion_cycle（stockapi 情绪周期表）是两个数据集、列名语义互不通用，
    不混用（见 coord_index CAPS 注释）。
    """
    api = _get_api()
    kwargs: Dict[str, Any] = {}
    if start_date:
        kwargs["date1"] = start_date.replace("-", "")
    if end_date:
        kwargs["date2"] = end_date.replace("-", "")
    data = api.market_sentiment(**kwargs)
    rows = []
    for r in _as_list(data):
        d = _ss(_pick(r, "date", "trade_date", "day"))
        if not d:
            continue
        rows.append({
            "date": _date10(d),
            "open": _sf(_pick(r, "p_open", "open")),
            "close": _sf(_pick(r, "p_close", "close")),
            "high": _sf(_pick(r, "p_high", "high")),
            "low": _sf(_pick(r, "p_low", "low")),
            "pre_close": _sf(_pick(r, "p_close_pre1d", "pre_close")),
            "modal_id": _pick(r, "modal_id", default=0),
        })
    return {"rows": rows, "total": len(rows)}


def fetch_sector_list(board_type: str = "industry", limit: int = 30,
                      sort_by: str = "", sort_dir: str = "desc") -> Dict[str, Any]:
    """板块行情排名（plates_rank，按当日热度）→ sector_list 契约行。

    契约行: {name, code, change_pct, price, volume, amount, turnover,
            up_count, down_count, lead_stock, lead_stock_code,
            lead_stock_pct, limit_up_count, total_mv, pe_ratio}
    zzshare 排名默认按热度/强度排序；sort_by/sort_dir 上游无对应参数，
    按契约忽略（顺序即上游排名顺序），不伪造排序语义。
    字段映射 ⚠️ 未实测采样（见文件头），缺失字段诚实置空/0。
    """
    pt = _PLATE_TYPE.get(str(board_type or "").strip().lower())
    if pt is None:
        raise ValueError("zzshare 不支持板块类型: %s（支持 industry/concept）" % board_type)

    api = _get_api()
    data = api.plates_rank(plate_type=pt, date1=_today(), limit=max(1, int(limit or 30)))
    rows = []
    for r in _as_list(data):
        code = _ss(_pick(r, "plate_code", "b_code", "code", "板块代码"))
        if not code:
            continue
        rows.append({
            "name": _ss(_pick(r, "plate_name", "name", "板块名称")),
            "code": code,
            "change_pct": _sf(_pick(r, "rate", "change_pct", "last_pct", "pct_chg", "涨跌幅")),
            "price": _sf(_pick(r, "plate_price", "price", "last_price", "点位")),
            "volume": _sf(_pick(r, "volume", "vol", "成交量")),
            "amount": _sf(_pick(r, "trade_money", "amount", "成交额")),
            "turnover": _sf(_pick(r, "turnover", "turnover_rate", "换手率")),
            "up_count": int(_sf(_pick(r, "up_count", "up_num", "上涨家数"), 0)),
            "down_count": int(_sf(_pick(r, "down_count", "down_num", "下跌家数"), 0)),
            "lead_stock": _ss(_pick(r, "lead_stock", "leader_name", "领涨股")),
            "lead_stock_code": _ss(_pick(r, "lead_stock_code", "leader_code", "领涨股代码")),
            "lead_stock_pct": _sf(_pick(r, "lead_stock_pct", "leader_pct", "领涨股涨跌幅")),
            "limit_up_count": int(_sf(_pick(r, "limit_up_count", "zt_num", "涨停家数"), 0)),
            "total_mv": _sf(_pick(r, "market_cap_cir", "total_mv", "market_value", "总市值")),
            "pe_ratio": _sf(_pick(r, "pe_ratio", "pe", "市盈率")),
        })
    return {"rows": rows}


def fetch_sector_stocks(board_code: str = "", limit: int = 10) -> Dict[str, Any]:
    """板块成分股（market_plate_stocks，按人气排名）→ sector_stocks 契约行。

    契约行: {code, name, price, change_pct, amount, turnover, is_limit_up}
    is_real=0 显式传入（历史排名不补取当前行情，见文件头）。
    字段映射 ⚠️ 未实测采样（见文件头），缺失字段诚实置空/0（is_limit_up 上游
    无涨停标记字段时置 False，不用涨幅阈值臆造）。
    """
    board_code = str(board_code or "").strip()
    if not board_code:
        raise ValueError("sector_stocks 需要 board_code")

    api = _get_api()
    data = api.market_plate_stocks(
        plate_type=_infer_plate_type(board_code),
        plate_code=board_code,
        date1=_today(),
        limit=max(1, int(limit or 10)),
        is_real=0,
    )
    rows = []
    for r in _as_list(data):
        code = _ss(_pick(r, "stock_code", "symbol_code", "ts_code", "code", "股票代码"))
        digits = "".join(ch for ch in code if ch.isdigit())[-6:]
        if not digits:
            continue
        rows.append({
            "code": digits,
            "name": _ss(_pick(r, "stock_name", "symbol_name", "name", "名称")),
            "price": _sf(_pick(r, "last_price", "price", "close", "最新价")),
            "change_pct": _sf(_pick(r, "last_pct", "change_pct", "pct_chg", "涨跌幅")),
            "amount": _sf(_pick(r, "amount", "成交额")),
            "turnover": _sf(_pick(r, "turnover_rate", "turnover", "换手率")),
            "is_limit_up": bool(_pick(r, "is_limit_up", "is_zt", default=False)),
        })
    return {"rows": rows}


from app.data_sources.provider_index import register  # noqa: E402


@register
class ZzshareIndexProvider:
    name = "zzshare"
    priority = 45          # 位于 eastmoney(40) 之后（同族能力重叠时东财字段实测核对过，优先）
    markets = {"CNStock"}
    capabilities = {
        "sector_list": fetch_sector_list,
        "sector_stocks": fetch_sector_stocks,
        "sentiment_kline": fetch_sentiment_kline,
    }

    def fetch(self, kind: str, **params) -> Dict[str, Any]:
        fn = self.capabilities.get(kind)
        if fn is None:
            from app.data_sources.dispatch import NotSupported
            return NotSupported(kind)
        return fn(**params)
