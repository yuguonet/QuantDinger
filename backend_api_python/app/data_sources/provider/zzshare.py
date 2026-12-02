# -*- coding: utf-8 -*-
"""
zzshare（自在量化）数据源 Provider — 经 zzshare SDK 获取 A 股 K 线与实时行情

SDK 来源: https://github.com/zzquant/zzshare （"自在量化的开放接口"）
安装:     pip install zzshare   （依赖仅 requests + pandas）
Token:    免费注册获取，设置环境变量 ZZSHARE_TOKEN 后 SDK 自动读取；
          不设置则匿名使用（限频较低）。本文件不写死任何凭据。

━━━ 1. 日线 K线 (open/kline/d) ━━━
  调用: api.query("v3/open/kline/d/{code}", {"date1","date2"})
  返回: {"x": ["20261120", ...],                    ← 交易日期 YYYYMMDD
         "y": [[open, close, high, low, pre_close], ...],
         "vol": [6722940, ...],                     ← 成交量（股）
         "turnover": [54, ...],                     ← 上游换手类指标，口径未证实，未使用
         "code": "600519"}
  交叉验证（2026-12-02，对拍新浪 getKLineData 不复权日线 600519）:
    OHLC、vol 逐字段一致 ⇒ **不复权、vol 单位为"股"** 可靠。
  备注: SDK 的 DataApi.daily()（Tushare 兼容版，含 qfq/hfq 复权）走
    /v3/market/kline/day，2026-12-02 实测从部分网络 GET 挂起无响应（POST 即 405，
    证明路由存在、仅 GET 挂住），故日线统一走稳定的 open/kline/d 端点。
    若日后该端点恢复且需要复权/换手率等扩展字段，可切换回 DataApi.daily()。

━━━ 2. 分钟 K线 (stk_mins) ━━━
  调用: api.stk_mins(ts_code, trade_time | start_time/end_time, freq, count)
  freq: 1min / 5min / 15min / 30min / 60min（本 Provider 映射 1m/5m/15m/30m/1H）
  返回列: ts_code, trade_time, open, high, low, close, vol, amount
  单位（README 明示）: vol=股, amount=元（保留两位小数）。
  单次区间查询最多返回最近 1000 根；区间跨度上限 1min/5min/15min/30min/60min
  分别为 60/180/365/365/730 个自然日。
  复权: 分钟线不支持复权参数 ⇒ 仅不复权（与全链路 fetch_kline 契约一致）。

━━━ 3. 实时快照 (rt_k) ━━━
  调用: api.rt_k(ts_code="600519.SH,000001.SZ")     ← 逗号分隔多只，原生批量
  返回列: ts_code, name, pre_close, high, open, low, close, vol, amount, num,
          ask_price1, ask_volume1, bid_price1, bid_volume1
  单位（README 明示）: vol=股, amount=元。

单位注意（重要，与全链路口径对齐）:
  - fetch_kline volume: 上游已"股"，不 ×100（与 sina/10jqka/xueqiu 同口径；
    tencent/sohu 的"手"才需要换算）
  - fetch_ticker / fetch_batch_quotes: volume 同为"股"，amount 为"元"
  - 价格字段直接是"元"，不需换算
  - 复权: 全接口仅支持不复权（日线端点实测与新浪不复权一致）

支持边界（2026-12-02 多市场实测）:
  - 股票（沪主板/科创/深主板/创业/北证）: 日线 OHLCV 与 sina/tencent/10jqka
    多源对拍一致（北证个别历史日源间有 0.1 元级差异，属上游数据差异，本层忠实透传）
  - 基金（15x/16x 深市 ETF、51x 沪市 ETF）: 上游 open/kline/d / rt_k 均不支持，
    fetch 返回空由降级链切换其他源（宁可缺接口，不可错数据）；代码归一不对基金臆加 .BJ

字段一致性:
  - K线 bars 只输出 time/open/high/low/close/volume（BaseDataSource 契约）
  - 行情输出 last/open/high/low/previousClose/volume/amount/name/symbol，
    并经 normalize_quote 补 change/changePercent
  - code 归一: 输入 SH600519/600519/600519.SH 均可；输出 symbol 为 6 位纯数字

━━━ 2026-12-02 与现有源对拍结论（4 股 × 15 日 + 5m + ticker）━━━
  - 日线 vs sina: OHLCV **逐字段完全一致**；vs tencent/sohu: 价格一致，
    volume 差≤整百股（对方原始"手"粒度）—— 本源精度更高，非错误
  - 实时 vs sina: last/prev/vol/amt **完全一致**（含量额精确值）
  - 5m vs tencent: 除开盘首根 bar 边界/集合竞价划分略有差异外基本一致；
    vs sina: 分钟聚合相位略偏（0.2~0.8%），但日线总量精确相等，属聚合口径差
  - 复权: 与 sina/sohu/tencent（均不复权）三方互证 ✅
  - 上游限频: 匿名档 rt_k 实测 1 req/min（报错文本明确），建议配置
    ZZSHARE_TOKEN；限频失败由降级链切换其他源，不阻塞调用方
"""

from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.data_sources.provider import (
    register,
    NotSupportedResult,
    normalize_quote,
    normalize_quotes,
)
from app.utils.logger import get_logger

logger = get_logger(__name__)

_TZ_CN = timezone(timedelta(hours=8))

# [并发常量] 最大并发线程数 — Coordinator.allocate_threads() 据此分配 worker。
# ⚠️ 请勿删除或随意修改: 此常量直接影响调度层线程分配，改错会导致请求过载或资源浪费。
# 选值依据: stk_mins 上游串行响应慢（单只 1~12s），并发升高只会排队撞 10s 硬超时；
#   实测 1 并发比 2 并发总耗时更短、超时更少，故默认 1。需上调走 env（配 token 后可酌情）。
# 同步位置: source_config.py max_workers 需与此值保持一致（未登记时走默认值，不影响调度）。
MAX_CONCURRENCY = max(1, int(os.getenv("QD_ZZSHARE_MAX_CONCURRENCY", "1")))

#: 单次批量行情请求的股票数上限（rt_k 原生批量；官方提示全市场建议分批）
_BATCH_QUOTE_CHUNK = 100

#: 分钟级周期 → SDK freq 参数
_MINUTE_FREQ = {
    "1m": "1min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1H": "60min",
}


# ================================================================
# SDK 客户端（懒加载 + 线程本地）
# ================================================================

_thread_local = threading.local()


def _get_api(timeout: float = 10.0):
    """获取线程本地的 zzshare DataApi 实例。

    - 懒加载: 首次调用才 import zzshare，未安装时不影响 provider 自动发现，
      仅在真正取数时失败（返回空，由 Coordinator 切换其他源）。
    - 线程本地: Coordinator 多 worker 并发时避免共享 requests.Session 竞争。
    - max_retries=0: 重试由上层 Coordinator/降级链统一管理，SDK 内部不再叠加重试
      （官方 Agent 指南: "不要同时开启多层无界重试"）。
    - token: SDK 自动读环境变量 ZZSHARE_TOKEN，未设置则匿名。
    """
    api = getattr(_thread_local, "api", None)
    if api is None:
        try:
            from zzshare.client import DataApi
        except ImportError as e:
            raise RuntimeError("zzshare 未安装（pip install zzshare）: %s" % e) from e
        api = DataApi(timeout=timeout, max_retries=0)
        _thread_local.api = api
    # 每次调用同步超时（Coordinator 按 kind 分配不同预算）
    try:
        api.timeout = float(timeout)
    except (TypeError, ValueError):
        pass
    return api


# ================================================================
# 代码归一
# ================================================================

def _pure_code(code: str) -> str:
    """提取 6 位纯数字代码: SH600519 / 600519.SH / sh600519 → 600519"""
    s = str(code or "").strip().upper()
    for sep in (".",):
        if sep in s:
            s = s.split(sep)[0]
    for prefix in ("SH", "SZ", "BJ"):
        if s.startswith(prefix):
            s = s[len(prefix):]
    return "".join(ch for ch in s if ch.isdigit())[-6:] if any(ch.isdigit() for ch in s) else ""


def _to_ts_code(code: str) -> str:
    """6 位代码 → zzshare/Tushare 后缀格式（000001 → 000001.SZ）。

    后缀推断规则与 zzshare SDK _to_tushare_ts_code 一致:
      6/5 开头 → SH（沪市含基金）；0/3 → SZ；8/4/2/9 → BJ（北交所）；
      其余（如 15x/16x 深市基金）→ 裸代码，不臆加 .BJ
      （旧实现兜底 .BJ 会把深市 ETF 误判成北交所标的，2026-12-02 修正）。
    """
    pure = _pure_code(code)
    if not pure:
        return ""
    if pure.startswith(("6", "5")):
        return pure + ".SH"
    if pure.startswith(("0", "3")):
        return pure + ".SZ"
    if pure.startswith(("8", "4", "2", "9")):
        return pure + ".BJ"
    return pure


# ================================================================
# 取数函数
# ================================================================

def _bar_time_daily(x: str) -> str:
    """日线时间归一: '20261120' / '2026-11-20' → '2026-11-20'"""
    s = str(x or "").strip().replace("-", "")
    if len(s) >= 8:
        return "%s-%s-%s" % (s[:4], s[4:6], s[6:8])
    return str(x)


def _bar_time_minute(trade_time: str) -> str:
    """分钟线时间归一 → 'YYYY-MM-DD HH:MM:00'。

    上游 trade_time 两种形态都要兼容（README: 格式如 20250403 或
    2025-04-03 14:30:00；stk_mins 实测列值为 YYYYMMDDHHMM 12 位串）。
    """
    s = str(trade_time or "").strip()
    if ":" in s:
        # 已带时分秒
        return s if len(s) >= 19 else (s + ":00")[:19]
    d = "".join(ch for ch in s if ch.isdigit())
    if len(d) == 8:                      # YYYYMMDD（日线形态误入）→ 当日 00:00
        return "%s-%s-%s 00:00:00" % (d[:4], d[4:6], d[6:8])
    if len(d) >= 12:                     # YYYYMMDDHHMM
        return "%s-%s-%s %s:%s:00" % (d[:4], d[4:6], d[6:8], d[8:10], d[10:12])
    return s


def _calc_start_date(count: int, timeframe: str) -> str:
    """count → 近似起始日期（自然日留 1.7 倍余量 + 30 天缓冲）。

    open/kline/d 只认日期区间不认 count，先估宽区间再按 count 截尾。
    """
    tf_days = {"1D": 1, "1W": 5}.get(timeframe, 1 / 240.0)
    cal_days = int(count * tf_days * 1.7) + 30
    start = datetime.now(_TZ_CN) - timedelta(days=max(cal_days, 30))
    return start.strftime("%Y%m%d")


def _fetch_daily_kline(code: str, count: int, start_date: str, end_date: str) -> Optional[List[Dict[str, Any]]]:
    """日线 K线（不复权）— open/kline/d 端点。

    返回 bars（time 升序，不截尾），失败返回 None。
    """
    api = _get_api()
    pure = _pure_code(code)
    if not pure:
        return None

    date2 = end_date.replace("-", "") if end_date else datetime.now(_TZ_CN).strftime("%Y%m%d")
    date1 = start_date.replace("-", "") if start_date else _calc_start_date(count, "1D")

    data = api.query("v3/open/kline/d/%s" % pure, params={"date1": date1, "date2": date2})
    if not isinstance(data, dict):
        return None

    xs = data.get("x") or []
    ys = data.get("y") or []
    vols = data.get("vol") or []
    bars: List[Dict[str, Any]] = []
    for i, x in enumerate(xs):
        if i >= len(ys):
            break
        y = ys[i]
        if not isinstance(y, (list, tuple)) or len(y) < 4:
            continue
        try:
            bars.append({
                "time": _bar_time_daily(x),
                "open": round(float(y[0]), 4),
                "high": round(float(y[2]), 4),
                "low": round(float(y[3]), 4),
                "close": round(float(y[1]), 4),
                # vol 上游为"股"（2026-12-02 与新浪逐字段对拍验证），不换算
                "volume": round(float(vols[i]) if i < len(vols) else 0.0, 2),
            })
        except (TypeError, ValueError):
            continue

    bars.sort(key=lambda b: b["time"])
    return bars or None


def _fetch_minute_kline(code: str, timeframe: str, count: int,
                        start_date: str, end_date: str) -> Optional[List[Dict[str, Any]]]:
    """分钟 K线（不复权）— stk_mins。

    时间窗语义（2026-12-02 对拍后修正）:
      - start_date == end_date（含只给其一）: 按单日查（trade_time=YYYYMMDD）。
        ⚠️ 上游 trade_time 模式只回当日 bar，不会跨日回溯 count（实测）。
      - start_date 与 end_date 都给:         区间查（start_time/end_time）
      - 都不给:                              **区间模式**按 count 估起点，
        保证与其他源「最近 count 根可跨日」的契约一致。
    """
    api = _get_api()
    ts_code = _to_ts_code(code)
    if not ts_code:
        return None
    freq = _MINUTE_FREQ.get(timeframe)
    if not freq:
        return None

    kwargs: Dict[str, Any] = {"ts_code": ts_code, "freq": freq}
    sd = start_date.replace("-", "") if start_date else ""
    ed = end_date.replace("-", "") if end_date else ""
    if sd and ed and sd != ed:
        kwargs["start_time"] = "%s 09:30:00" % sd
        kwargs["end_time"] = "%s 15:00:00" % ed
        kwargs["count"] = count
    elif sd or ed:
        # 单日语义（调用方明确给了单个日期）
        kwargs["trade_time"] = sd or ed
        kwargs["count"] = count
    else:
        # 无日期 → 区间模式估起点（count 根可跨日），与其他源契约对齐
        bars_per_day = {"1m": 240, "5m": 48, "15m": 16, "30m": 8, "1H": 4}.get(timeframe, 48)
        days_needed = int((count or bars_per_day) / bars_per_day) + 1
        cal_days = int(days_needed * 1.7) + 5
        start_dt = datetime.now(_TZ_CN) - timedelta(days=cal_days)
        kwargs["start_time"] = "%s 09:30:00" % start_dt.strftime("%Y%m%d")
        kwargs["end_time"] = "%s 15:00:00" % datetime.now(_TZ_CN).strftime("%Y%m%d")
        kwargs["count"] = count

    df = api.stk_mins(**kwargs)
    if df is None or getattr(df, "empty", True):
        return None

    bars: List[Dict[str, Any]] = []
    for row in df.to_dict("records"):
        try:
            bars.append({
                "time": _bar_time_minute(row.get("trade_time")),
                "open": round(float(row.get("open")), 4),
                "high": round(float(row.get("high")), 4),
                "low": round(float(row.get("low")), 4),
                "close": round(float(row.get("close")), 4),
                "volume": round(float(row.get("vol") or 0), 2),   # 上游"股"
            })
        except (TypeError, ValueError):
            continue

    bars.sort(key=lambda b: b["time"])
    return bars or None


def _quote_from_rt_row(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """rt_k 单行 → 标准行情 dict（字段口径见文件头）"""
    ts_code = str(row.get("ts_code") or "")
    try:
        last = float(row.get("close") or 0)
    except (TypeError, ValueError):
        return None
    if last <= 0:
        return None

    def _f(key: str) -> float:
        try:
            return float(row.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0

    q = {
        "code": _pure_code(ts_code),
        "symbol": _pure_code(ts_code),
        "name": str(row.get("name") or ""),
        "last": last,
        "open": _f("open"),
        "high": _f("high"),
        "low": _f("low"),
        "previousClose": _f("pre_close"),
        "volume": round(_f("vol"), 2),        # 上游"股"
        "amount": round(_f("amount"), 2),     # 上游"元"
        "amount_unit": "元",
    }
    normalize_quote(q)
    return q


def _fetch_rt_quotes(codes: List[str], timeout: float = 10.0) -> Dict[str, Dict[str, Any]]:
    """rt_k 批量实时快照 → {code: quote}（key 为 6 位纯数字）"""
    api = _get_api(timeout)
    ts_codes = [t for t in (_to_ts_code(c) for c in codes) if t]
    if not ts_codes:
        return {}

    result: Dict[str, Dict[str, Any]] = {}
    for i in range(0, len(ts_codes), _BATCH_QUOTE_CHUNK):
        chunk = ts_codes[i:i + _BATCH_QUOTE_CHUNK]
        try:
            df = api.rt_k(ts_code=",".join(chunk))
        except Exception as e:
            logger.warning("[zzshare] rt_k 批量行情失败(第%d批): %s", i // _BATCH_QUOTE_CHUNK, e)
            continue
        if df is None or getattr(df, "empty", True):
            continue
        for row in df.to_dict("records"):
            q = _quote_from_rt_row(row)
            if q:
                result[q["code"]] = q
    normalize_quotes(result)
    return result


# ================================================================
# Provider 注册
# ================================================================

@register(priority=30)
class ZzshareDataSource:
    """
    zzshare（自在量化）数据源 — A股数据源（priority=30，降级链中段）。

    能力:
      - K线: 日线（open/kline/d，实测与新浪不复权逐字段一致）
             + 1m/5m/15m/30m/1H 分钟线（stk_mins，真 OHLC）
      - 实时行情: rt_k 原生批量（单请求多只，含买卖一档）
      - 全市场批量: kline_batch 由 Coordinator 并发调度 fetch_kline

    ★ 1W/1M 未声明: zzshare 无周/月线端点，不做客户端聚合伪装，
      需要周线时由降级链中其他源（tencent/sina 等）承担。

    复权: 仅不复权（见文件头"单位注意"）。

    线程安全性:
      - DataApi 实例线程本地持有（_get_api），跨线程不共享 Session
    """

    name = "zzshare"
    priority = 30
    max_concurrency = MAX_CONCURRENCY
    # zzshare 匿名调用限频较低（官方明示），主动留请求间隔，避免 429
    min_interval = 0.2
    jitter_min = 0.1
    jitter_max = 0.4

    capabilities = {
        "kline": True,
        "kline_priority": 30,
        "kline_tf": {"1D", "1m", "5m", "15m", "30m", "1H"},
        "kline_batch": True,
        "kline_batch_priority": 30,
        "quote": True,
        "quote_priority": 30,
        "batch_quote": True,
        "batch_quote_priority": 30,
        "hk": False,
        "markets": {"CNStock"},
    }

    def prepare(self) -> bool:
        """SDK 无前置依赖（cookie/探测均不需要），默认就绪。

        zzshare 未安装时返回 False，Coordinator 直接跳过本源不浪费请求。
        """
        try:
            import zzshare  # noqa: F401
            return True
        except ImportError:
            logger.warning("[zzshare] SDK 未安装，跳过本源（pip install zzshare）")
            return False

    def fetch_kline(
        self, code: str, timeframe: str = "1D", count: int = 200,
        timeout: int = 10,
        start_date: str = "", end_date: str = "",
    ) -> Dict[str, Any]:
        """获取单只股票K线（不复权）。支持 1D + 1m/5m/15m/30m/1H。

        1W/1M → NotSupportedResult（上游无端点，见类 docstring）。
        """
        if timeframe in ("1W", "1M"):
            return NotSupportedResult(self.name, "fetch_kline",
                                      "zzshare 无 %s 端点（不做客户端聚合）" % timeframe)
        try:
            if timeframe == "1D":
                data = _fetch_daily_kline(code, count, start_date, end_date)
            elif timeframe in _MINUTE_FREQ:
                data = _fetch_minute_kline(code, timeframe, count, start_date, end_date)
            else:
                return NotSupportedResult(self.name, "fetch_kline",
                                          "zzshare 不支持 %s" % timeframe)
        except Exception as e:
            logger.warning("[zzshare] fetch_kline %s %s 失败: %s", code, timeframe, e)
            return {}

        if not data:
            return {}
        # 与 BaseDataSource.filter_and_limit 语义一致: 截尾取最新 count 根
        if count and len(data) > count:
            data = data[-count:]
        return {"bars": data, "count": len(data)}

    def fetch_ticker(self, code: str, timeout: int = 8) -> Optional[Dict[str, Any]]:
        """获取单只股票实时行情快照（rt_k）。"""
        try:
            quotes = _fetch_rt_quotes([code], timeout=timeout)
        except Exception as e:
            logger.warning("[zzshare] fetch_ticker %s 失败: %s", code, e)
            return None
        return quotes.get(_pure_code(code))

    def fetch_batch_quotes(self, codes: List[str], timeout: int = 10) -> Dict[str, Dict[str, Any]]:
        """批量获取实时行情快照（rt_k 原生批量，超出 _BATCH_QUOTE_CHUNK 自动分批）。"""
        try:
            return _fetch_rt_quotes(codes, timeout=timeout)
        except Exception as e:
            logger.warning("[zzshare] fetch_batch_quotes 失败: %s", e)
            return {}
