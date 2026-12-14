# -*- coding: utf-8 -*-
"""
zzshare（自在量化）数据源 Provider — 榜单族（hot_rank / limit_up_pool / dragon_tiger）

SDK 来源: https://github.com/zzquant/zzshare ；安装: pip install zzshare
Token:    环境变量 ZZSHARE_TOKEN（SDK 自动读取），未设置则匿名（限频较低）。

━━━ 接口与字段映射核对状态（重要）━━━
  hot_rank        ← ths_hot_top(date1, top_n)
                    ✅ 2026-12-02 实测采样核对（symbol_code/symbol_name/rank/
                    rank_diff/last_pct/last_price 等字段逐一确认）
  uplimit_reason  ← review_uplimit_reason_open(date1) / stock_uplimit_reason(code,date)
                    ✅ 2026-12-02 实测采样核对（date/stock_code/stock_name/reason
                    四字段确认）；个股未涨停时上游抛业务错“无数据”，本层转空 rows
                    （合法空，非取数失败）
  uplimit_hot     ← uplimit_hot(date1, board)
                    ✅ 2026-12-02 实测采样核对（复合结构：plate=题材热度榜
                    [name,code,score]，plate_stocks/plate_stocks_zb=涨停/炸板股明细，
                    字段 stock_code/stock_name/up_limit_type/up_limit_time/
                    up_limit_desc/up_limit_keep_times 均已确认）
  limit_up_pool   ← uplimit_stocks(date1)
                    ⚠️ 上游字段名未实测采到（采样时端点持续超时）；映射按本 SDK
                    已确认命名风格（同 uplimit_hot 的 plate_stocks 字段族）+
                    Tushare 兼容名 + 中文别名 三系容错，缺失字段诚实置空/0。
  dragon_tiger    ← lhb_list(date1) 逐交易日循环
                    ⚠️ 同上；lhb_list 2026-12-02 实测持续返回空列表（含 README
                    示例日期），疑为服务端数据/限频问题，字段名未采到。

  上游挂起背景: 2026-12-02 从境外沙箱访问 api.zizizaizai.com，/v3/market/kline/*、
  uplimit_stocks、plates_rank 等端点 GET 持续挂起（POST 即 405，路由存在），疑为
  匿名档限频 + 跨境链路问题；open/kline/d、trade_days、ths_hot_top 稳定可达。
  在国内网络（项目部署环境）预估正常。**接入后请先跑
  `python scripts/verify_zzshare_fields.py` 核对上述 ⚠️ 接口的实际字段名**，
  若与容错映射不符，只需改本文件的 _pick() 别名表。

单位注意（重要）:
  - amount: 本族契约为"元"（与 provider_pool/akshare 同构）；zzshare 各接口
    amount 单位 README 明示为"元"的接口直接透传，未知的不换算只透传原值
    （AGENT_GUIDE: "不能把其他接口 amount 直接视为同一单位"，故不做臆测换算）
  - price/close_price: 元，直接透传
  - 连板数: 优先取数值字段，缺失时从 up_limit_desc（README 示例 '2连板'）解析
  - 封板/炸板时间: 归一为 HH:MM:SS（库表 zt_time / break_time 基准格式，
    下游按冒号切分判 14:30+ 封板，无冒号值会被静默跳过）

复权: 本族为榜单/快照数据，不涉及 K 线复权。
"""

from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.utils.logger import get_logger

logger = get_logger(__name__)

_TZ_CN = timezone(timedelta(hours=8))

#: dragon_tiger 区间查询的最大交易日数（红线: 阈值走 env，不硬编码在逻辑里）
_LHB_MAX_DAYS = int(os.getenv("QD_ZSHARE_LHB_MAX_DAYS", "31"))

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
# 字段映射小工具
# ================================================================

def _pick(row: Dict[str, Any], *names: str, default: Any = "") -> Any:
    """按别名链取字段值（zzshare 风格 / Tushare 兼容名 / 中文名 三系容错）。"""
    for n in names:
        v = row.get(n)
        if v is not None and v != "":
            return v
    return default


def _sf(v: Any, default: float = 0.0) -> float:
    """safe float"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _ss(v: Any, default: str = "") -> str:
    """safe str"""
    return str(v).strip() if v is not None else default


def _norm_hhmmss(v: Any) -> str:
    """封板/炸板时间归一为 HH:MM:SS（与 provider_pool/akshare._norm_hhmmss 同语义）。

    '092500' / 92500 / '2026-10-30 09:25:00' / '09:25:00' → '09:25:00'。
    """
    s = _ss(v)
    if not s:
        return ""
    if ":" in s:
        return s.split(" ")[-1][:8]
    d = "".join(ch for ch in s if ch.isdigit())
    if len(d) == 4:
        return "%s:%s:00" % (d[:2], d[2:4])
    if len(d) >= 5:
        d = d[-6:].zfill(6)
        return "%s:%s:%s" % (d[:2], d[2:4], d[4:6])
    return ""


def _zt_days(row: Dict[str, Any]) -> int:
    """连板数: 数值字段优先，缺失时从 up_limit_desc（如 '2连板'）解析。"""
    for key in ("up_limit_keep_times", "continuous_zt_days", "zt_days", "up_limit_days", "连板数"):
        v = row.get(key)
        if v is not None and v != "":
            try:
                return int(float(v))
            except (TypeError, ValueError):
                pass
    desc = _ss(_pick(row, "up_limit_desc", "limit_desc", "连板", "涨停梯队"))
    digits = "".join(ch for ch in desc if ch.isdigit())
    return int(digits) if digits else 1


def _code6(row: Dict[str, Any]) -> str:
    """股票代码 → 6 位纯数字（zzshare symbol_code / Tushare ts_code / 中文代码）。"""
    raw = _ss(_pick(row, "symbol_code", "ts_code", "stock_code", "code", "证券代码", "代码"))
    digits = "".join(ch for ch in raw if ch.isdigit())
    return digits[-6:] if len(digits) >= 6 else digits


def _date10(v: Any, fallback: str = "") -> str:
    """日期归一 'YYYY-MM-DD'（10 位截断，兼容 YYYYMMDD）。"""
    s = _ss(v)[:10].replace("/", "-")
    if len(s) == 8 and s.isdigit():
        return "%s-%s-%s" % (s[:4], s[4:6], s[6:8])
    return s or fallback


def _as_list(data: Any) -> List[Dict[str, Any]]:
    """SDK 返回 list / DataFrame / dict(list=...) 三种形态统一成 dict 列表。"""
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


# ================================================================
# 取数函数 —— 失败即抛（dispatch 约定），空 rows 是合法成功
# ================================================================

def fetch_hot_rank(date1: str = "", top_n: int = 100) -> Dict[str, Any]:
    """人气榜（同花顺热搜 Top N）→ {"rows": [{rank, stock_code, ...}]}。

    字段映射 ✅ 已实测核对（2026-12-02）。
    popularity_score 上游无人气值字段 → 诚实置 0（同 provider_pool/sina 约定）。
    """
    api = _get_api()
    kwargs: Dict[str, Any] = {"top_n": top_n}
    if date1:
        kwargs["date1"] = date1.replace("-", "")
    data = api.ths_hot_top(**kwargs)
    rows = []
    for r in _as_list(data):
        code = _code6(r)
        if not code:
            continue
        rows.append({
            "rank": int(_sf(_pick(r, "rank", "排名"), 0)),
            "stock_code": code,
            "stock_name": _ss(_pick(r, "symbol_name", "name", "股票名称")),
            "price": _sf(_pick(r, "last_price", "price", "最新价")),
            "change_percent": _sf(_pick(r, "last_pct", "change_percent", "pct_chg", "涨跌幅")),
            "popularity_score": 0,  # 上游无人气值字段，诚实置 0
            "current_rank_change": _ss(_pick(r, "rank_diff", "rank_change", "排名变化")),
        })
    return {"rows": rows}


def fetch_limit_up_pool(trade_date: str = "") -> Dict[str, Any]:
    """涨停池（当日全部涨停记录，上游排除炸板/未涨停）→ zt_pool 契约行。

    字段映射 ⚠️ 未实测采样（见文件头），按三系别名容错；缺失字段诚实置空/0。
    """
    api = _get_api()
    date1 = trade_date.replace("-", "") if trade_date else datetime.now(_TZ_CN).strftime("%Y%m%d")
    data = api.uplimit_stocks(date1=date1)
    rows = []
    for r in _as_list(data):
        code = _code6(r)
        if not code:
            continue
        rows.append({
            "stock_code": code,
            "stock_name": _ss(_pick(r, "stock_name", "symbol_name", "name", "名称")),
            "trade_date": _date10(_pick(r, "trade_date", "collect_date", "date"), trade_date),
            "price": _sf(_pick(r, "last_price", "price", "close", "最新价")),
            "change_percent": _sf(_pick(r, "last_pct", "change_percent", "pct_chg", "涨跌幅")),
            "continuous_zt_days": _zt_days(r),
            "zt_time": _norm_hhmmss(_pick(r, "zt_time", "up_limit_time", "first_zt_time",
                                          "封板时间", "首次封板时间", "涨停时间")),
            "seal_amount": _sf(_pick(r, "seal_amount", "seal_money", "封板资金", "封单资金")),
            "turnover_rate": _sf(_pick(r, "turnover_rate", "turnover", "换手率")),
            # akshare 版契约: volume 与 amount 同为成交额口径（_normalize_zt_pool 同构）
            "amount": _sf(_pick(r, "amount", "turnover_amount", "成交额")),
            "volume": _sf(_pick(r, "volume", "amount", "成交额", "成交量")),
            "sector": _ss(_pick(r, "sector", "industry", "plate_name", "所属行业")),
            "reason": _ss(_pick(r, "reason", "up_limit_reason", "涨停原因")),
            "open_count": int(_sf(_pick(r, "open_count", "break_count", "炸板次数"), 0)),
        })
    return {"rows": rows}


def fetch_dragon_tiger(start_date: str = "", end_date: str = "") -> Dict[str, Any]:
    """龙虎榜（lhb_list 逐交易日合并）→ dragon_tiger 契约行。

    字段映射 ⚠️ 未实测采样（见文件头），按三系别名容错；缺失字段诚实置空/0。
    区间 ≤ QD_ZSHARE_LHB_MAX_DAYS（默认 31）个交易日，超出截断到最近段。
    """
    api = _get_api()
    today = datetime.now(_TZ_CN).strftime("%Y-%m-%d")
    ed = _date10(end_date, today)
    sd = _date10(start_date, ed)

    # 交易日列表用 zzshare 自己的 trade_days（区间接口实测可用）
    days = [_date10(d) for d in (api.trade_days(day_start=sd.replace("-", ""),
                                               day_end=ed.replace("-", "")) or [])]
    days = [d for d in days if sd <= d <= ed]
    if len(days) > _LHB_MAX_DAYS:
        logger.warning("[zzshare] dragon_tiger 区间 %d 个交易日超过上限 %d，截取最近段",
                       len(days), _LHB_MAX_DAYS)
        days = days[-_LHB_MAX_DAYS:]

    rows: List[Dict[str, Any]] = []
    for d in days:
        data = api.lhb_list(date1=d.replace("-", ""))
        for r in _as_list(data):
            code = _code6(r)
            if not code:
                continue
            rows.append({
                "stock_code": code,
                "stock_name": _ss(_pick(r, "stock_name", "symbol_name", "name", "名称")),
                "trade_date": _date10(_pick(r, "trade_date", "collect_date", "date"), d),
                "reason": _ss(_pick(r, "reason", "explanation", "解读", "上榜原因"))[:100],
                "buy_amount": _sf(_pick(r, "buy_amount", "买入额", "buy")),
                "sell_amount": _sf(_pick(r, "sell_amount", "卖出额", "sell")),
                "net_amount": _sf(_pick(r, "net_amount", "net_buy", "净买额", "龙虎榜净买额")),
                "change_percent": _sf(_pick(r, "last_pct", "change_percent", "pct_chg", "涨跌幅")),
                "close_price": _sf(_pick(r, "last_price", "close_price", "close", "收盘价")),
                "turnover_rate": _sf(_pick(r, "turnover_rate", "换手率")),
                "amount": _sf(_pick(r, "amount", "lhb_amount", "龙虎榜成交额", "成交额")),
                "buy_seat_count": int(_sf(_pick(r, "buy_seat_count", "buyer_num", "买入席位数"), 0)),
                "sell_seat_count": int(_sf(_pick(r, "sell_seat_count", "seller_num", "卖出席位数"), 0)),
            })
    return {"rows": rows}


def fetch_uplimit_reason(trade_date: str = "", stock_code: str = "") -> Dict[str, Any]:
    """涨停原因（个股 → stock_uplimit_reason；全市场 → review_uplimit_reason_open）。

    字段映射 ✅ 已实测核对（2026-12-02），两种上游形态:
      - 全市场 review_uplimit_reason_open: list[{date, stock_code, stock_name, reason}]
        （reason 为"题材；逻辑分析"合并长文本，不拆分，原样透传）
      - 个股 stock_uplimit_reason: **单条 dict**（不是 list！）含富字段:
        date1/plate_code/plate_name/stock_price/up_limit_keep_times/up_limit_desc/
        up_limit_type/up_limit_time/reason/fengdan_money/fengdan_rate/market_type 等
    契约行 = 统一超集；全市场行缺的富字段诚实置空/0。
    个股未涨停时上游抛业务错"无数据" ⇒ 返回空 rows（合法空，非取数失败）。
    """
    api = _get_api()
    date1 = trade_date.replace("-", "") if trade_date else datetime.now(_TZ_CN).strftime("%Y%m%d")
    if stock_code:
        try:
            data = api.stock_uplimit_reason(stock_code=_code6({"code": stock_code}), date=date1)
        except Exception as e:
            # 业务级"无数据"＝该股当日未涨停/无归因，合法空；其余错误照抛
            if type(e).__name__ == "ApiBusinessError":
                return {"rows": []}
            raise
    else:
        data = api.review_uplimit_reason_open(date1=date1)

    # 个股接口返回单条 dict，先归一成列表
    if isinstance(data, dict):
        data = [data]

    rows = []
    for r in _as_list(data):
        code = _code6(r)
        if not code:
            continue
        rows.append({
            "stock_code": code,
            "stock_name": _ss(_pick(r, "stock_name", "symbol_name", "name", "名称")),
            # 两种上游日期键不同: 全市场=date，个股=date1
            "trade_date": _date10(_pick(r, "date", "date1", "trade_date", "collect_date"), trade_date),
            "reason": _ss(_pick(r, "reason", "up_limit_reason", "涨停原因")),
            # —— 以下富字段仅个股接口提供，全市场行诚实置空/0 ——
            "plate_code": _ss(_pick(r, "plate_code")),
            "plate_name": _ss(_pick(r, "plate_name")),
            "price": _sf(_pick(r, "stock_price", "price")),
            "up_limit_desc": _ss(_pick(r, "up_limit_desc")),
            "continuous_zt_days": int(_sf(_pick(r, "up_limit_keep_times"), 0)),
            "up_limit_time": _norm_hhmmss(_pick(r, "up_limit_time")),
            "seal_amount": _sf(_pick(r, "fengdan_money", "seal_amount")),
            "seal_rate": _sf(_pick(r, "fengdan_rate", "seal_rate")),
            "market_type": _ss(_pick(r, "market_type")),
        })
    return {"rows": rows}


def fetch_uplimit_hot(trade_date: str = "", board: str = "") -> Dict[str, Any]:
    """当日涨停热门板块及连板梯队（题材热度）。

    字段映射 ✅ 已实测核对（2026-12-02，上游为复合结构）:
      plate:            [[plate_name, plate_code, heat_score], ...]  ← 题材热度榜
      plate_stocks:     {plate_code: [涨停股明细]}  含 up_limit_desc("3连板")、
                        up_limit_keep_times(3)、up_limit_time("09:30")、up_limit_type("一")
      plate_stocks_zb:  {plate_code: [炸板股明细]}  up_limit_type="炸"
    契约行 = 题材热度榜逐行 + 嵌套的涨停/炸板股明细（字段同上，已归一）。
    """
    api = _get_api()
    kwargs: Dict[str, Any] = {}
    if trade_date:
        kwargs["date1"] = trade_date.replace("-", "")
    if board:
        kwargs["board"] = board
    data = api.uplimit_hot(**kwargs)
    if not isinstance(data, dict):
        return {"rows": []}

    plates = data.get("plate") or []
    stocks_by_plate = data.get("plate_stocks") or {}
    broken_by_plate = data.get("plate_stocks_zb") or {}

    def _stock_rows(items: Any) -> List[Dict[str, Any]]:
        out = []
        for s in items or []:
            if not isinstance(s, dict):
                continue
            out.append({
                "stock_code": _code6(s),
                "stock_name": _ss(_pick(s, "stock_name", "name", "名称")),
                "up_limit_type": _ss(_pick(s, "up_limit_type")),
                "up_limit_time": _norm_hhmmss(_pick(s, "up_limit_time")),
                "up_limit_desc": _ss(_pick(s, "up_limit_desc")),
                "continuous_zt_days": _zt_days(s),
            })
        return out

    rows = []
    for i, item in enumerate(plates):
        # plate 行格式: [plate_name, plate_code, heat_score]
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        p_name, p_code = _ss(item[0]), _ss(item[1])
        heat = _sf(item[2]) if len(item) > 2 else 0.0
        up_rows = _stock_rows(stocks_by_plate.get(p_code))
        rows.append({
            "rank": i + 1,
            "plate_code": p_code,
            "plate_name": p_name,
            "heat_score": heat,
            "up_limit_count": len(up_rows),
            "broken_count": len(broken_by_plate.get(p_code) or []),
            "up_limit_stocks": up_rows,
            "broken_stocks": _stock_rows(broken_by_plate.get(p_code)),
        })
    return {"rows": rows}


from app.data_sources.provider_pool import register  # noqa: E402


@register
class ZzsharePoolProvider:
    name = "zzshare"
    priority = 30          # 位于 sina(10)/eastmoney_search(20) 之后、akshare(50) 之前
    markets = {"CNStock"}
    # 2026-12-14 摘除 limit_up_pool / dragon_tiger（换乘 akshare 供数）：
    #   · zzshare.uplimit_stocks 是「涨停复盘」数据集（581 条，原始字段无 price/
    #     change_percent/seal_amount/turnover_rate，只有 fd_close/fd_max/up_limit_desc 等），
    #     经 fetch_limit_up_pool 映射后 580 行全 0 —— 假涨停池；
    #   · zzshare.lhb_list 对目标日期返回空 {"rows":[]}；
    #   二者又都通过 is_rows 校验 ⇒ 被 dispatch 判「成功」，把 true 值源 akshare
    #   （limit_up_pool=50 行 @+10%、dragon_tiger=75 条）永久挡在身后（priority 30<50）。
    #   摘除后这两个 kind 由 akshare 供数；zzshare 只保留它真正擅长的 hot_rank /
    #   uplimit_reason / uplimit_hot。fetch_limit_up_pool/fetch_dragon_tiger 保留作参考实现，
    #   不再接线（若要重启，须先按真实 payload 重写字段映射）。
    capabilities = {
        "hot_rank": fetch_hot_rank,
        "uplimit_reason": fetch_uplimit_reason,
        "uplimit_hot": fetch_uplimit_hot,
    }

    def fetch(self, kind: str, **params) -> Dict[str, Any]:
        fn = self.capabilities.get(kind)
        if fn is None:
            from app.data_sources.dispatch import NotSupported
            return NotSupported(kind)
        return fn(**params)
