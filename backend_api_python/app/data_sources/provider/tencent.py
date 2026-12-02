# -*- coding: utf-8 -*-
"""
腾讯财经数据源 Provider

API来源 & 最新信息:
  - 浏览器F12抓包 https://gu.qq.com/ 或 https://stockapp.finance.qq.com/
  - 行情: qt.gtimg.cn/q=sh600519（经典接口，多年未变）
  - K线分钟: ifzq.gtimg.cn/appstock/app/kline/mkline?param=sh600519,m15,300
  - K线日周: appstock/app/fqkline/get，web.ifzq 与 ifzq 双主机镜像
    （WAF 按 host 独立限流，主机被 501 时自动切换，见 _fetch_fqkline）
  - mkline: 分钟线（m1/m5/m15/m30/m60），不支持复权
  - fqkline: 日/周线（day/week），支持前/后复权

支持的功能:
  - K线: ✅ 全周期 1m/5m/15m/30m/1H/1D/1W
  - fetch_ticker: ✅ 单只实时行情（qt.gtimg.cn）
  - fetch_batch_quotes: ✅ 原生批量（qt.gtimg.cn/q=a,b,c 500只/批）

  - 港股: ✅ 支持港股K线和行情

单位注意（重要）:
  - fetch_ticker: parts[3]=最新价(元), parts[6]=成交量, 经 _volume_to_shares 判单位转"股"
  - fetch_batch_quotes: 同上
  - fetch_kline (_rows_to_dicts): volume(r[5]) 经 qt 行判单位转"股"（2026-12-02 补修：
    原无条件 ×100，科创板 688/689 上游已返回"股"时被二次放大 100 倍，行情路径
    2026-10-23 已修而 K线路径漏修）
  - 所有价格单位都是"元"，不需要÷
"""

from __future__ import annotations

import itertools
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

import requests

from app.data_sources.normalizer import (
    normalize_cn_code as to_tencent_code, normalize_hk_code,
)
from app.data_sources.rate_limiter import (
    get_request_headers, get_tencent_limiter,
)
from app.data_sources.provider import register, NotSupportedResult
from app.utils.logger import get_logger

logger = get_logger(__name__)


# ================================================================
# Referer 轮换池 — 提高访问成功率
# ================================================================

class _RefererPool:
    """线程安全的 Referer 轮换池"""

    def __init__(self, referers: List[str]):
        self._referers = referers
        self._cycle = itertools.cycle(referers)
        self._lock = threading.Lock()

    def next(self) -> str:
        with self._lock:
            return next(self._cycle)


# 腾讯 K线接口 Referer 池
_tc_kline_referers = _RefererPool([
    "https://gu.qq.com/",
    "https://finance.qq.com/",
    "https://stockapp.finance.qq.com/",
    "https://stock.qq.com/",
])

# fqkline 镜像主机: 同一 API，但 WAF 按 host 独立限流。
# 批量抓取时被封的那台会持续返回 501（HTML 挑战页），另一台仍可正常 200；
# 实测两台状态会随时间互换（2026-11-24: web 被封时 ifzq 可用，数分钟后反转）。
# 因此不能写死主机，必须"记住最近可用主机 + 501 时切换"。
_TC_FQ_HOSTS = ("https://web.ifzq.gtimg.cn", "https://ifzq.gtimg.cn")
_tc_fq_host = _TC_FQ_HOSTS[0]
_tc_fq_host_lock = threading.Lock()


def _fetch_fqkline(params: Dict[str, str], timeout: float):
    """请求腾讯 fqkline，501 时自动切换镜像主机。

    Returns:
        requests.Response（最后一次尝试）；全部 501 时 status_code 仍为 501，
        由上层的 501 分支统一跳过该源。
    """
    global _tc_fq_host
    with _tc_fq_host_lock:
        first = _tc_fq_host
    hosts = [first] + [h for h in _TC_FQ_HOSTS if h != first]

    resp = None
    for host in hosts:
        resp = requests.get(
            host + "/appstock/app/fqkline/get",
            headers=get_request_headers(referer=_tc_kline_referers.next()),
            params=params, timeout=timeout,
        )
        if resp.status_code != 501:
            if host != first:
                with _tc_fq_host_lock:
                    _tc_fq_host = host
                logger.info("[tencent] fqkline 主机切换 → %s", host)
            return resp
    return resp

# 腾讯行情接口 Referer 池
_tc_quote_referers = _RefererPool([
    "https://qt.gtimg.cn/",
    "https://gu.qq.com/",
    "https://finance.qq.com/",
    "https://stockapp.finance.qq.com/",
])


def _lower(code: str) -> str:
    """将股票代码转为小写并去除首尾空格，用于腾讯API参数"""
    return (code or "").strip().lower()


# 内部周期 → 腾讯API参数映射
_TF_MAP = {
    "1m": ("mkline", "m1"),   "5m": ("mkline", "m5"),
    "15m": ("mkline", "m15"), "30m": ("mkline", "m30"),
    "1H": ("mkline", "m60"),
    "1D": ("fqkline", "day"), "1W": ("fqkline", "week"),
}


def _split_dt(v) -> tuple:
    """把 8/10/12/14 位数字时间戳拆成 (完整时间, 日期)。

    实测 mkline（分钟线）返回 "202608261445"（12 位）与 "202610151500"，
    fqkline（日线）返回 "2026-08-26"；原先的格式表既不含 12 位数字，
    落到时间戳分支又因 1970 越界失败 → 分钟线整段被丢弃。
    """
    s = str(v or "").strip()
    if s.isdigit():
        if len(s) == 12:
            return ("%s-%s-%s %s:%s:00" % (s[:4], s[4:6], s[6:8], s[8:10], s[10:12]), None)
        if len(s) == 14:
            return ("%s-%s-%s %s:%s:%s" % (s[:4], s[4:6], s[6:8], s[8:10], s[10:12], s[12:14]), None)
        if len(s) == 10:
            return ("%s-%s-%s" % (s[:4], s[4:6], s[6:8]), None)
        if len(s) == 8:
            return (None, "%s-%s-%s" % (s[:4], s[4:6], s[6:8]))
    for fmt, has_time in (("%Y-%m-%d %H:%M:%S", True), ("%Y-%m-%d %H:%M", True),
                          ("%Y-%m-%d", False), ("%Y/%m/%d", False)):
        try:
            dt = datetime.strptime(s, fmt)
            return (dt.strftime("%Y-%m-%d %H:%M:%S") if has_time else None,
                    dt.strftime("%Y-%m-%d"))
        except ValueError:
            continue
    # 纯数字时间戳（毫秒/秒）兜底 — 用本地时区，避免 UTC 偏移
    try:
        ts = int(float(s))
        if ts > 10 ** 12:
            ts = ts // 1000
        return (datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"), None)
    except (ValueError, OverflowError, OSError):
        return (None, None)


def _parse_time(ds: str) -> Optional[str]:
    """解析时间字符串为标准格式 'YYYY-MM-DD HH:MM:SS' 或 'YYYY-MM-DD'"""
    raw = str(ds or "").strip()
    if not raw:
        return None
    full, day_only = _split_dt(raw)
    if full:
        return full
    if day_only:
        return day_only
    full, day_only = _split_dt(raw)
    if full:
        return full
    if day_only:
        return day_only
    # 纯数字时间戳（毫秒/秒）
    try:
        ts = int(float(raw))
        if ts > 10**12:
            ts = ts // 1000
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _rows_to_dicts(rows: list, timeframe: str = "1D",
                   quote_row: Optional[list] = None,
                   vol_factor: Optional[float] = None) -> List[Dict[str, Any]]:
    """将腾讯API返回的原始行数据转换为标准化K线字典列表。

    quote_row: mkline 响应里的 qt.<code> 实时行情行，含日期；
               分钟线 rows 的时间只有 "HH:MM:SS"，需用它补全日期。
    vol_factor: volume 单位因子（1.0=已是股, 100.0=手→股），由 _kline_vol_factor
               判定后传入；None=判不出 ⇒ volume 置 None（不猜，见 _kline_vol_factor）。
    """
    out = []
    _daily_tfs = {"1D", "1W"}
    _qdate = ""
    if isinstance(quote_row, (list, tuple)) and len(quote_row) > 30:
        _rt = str(quote_row[30]).strip()
        if len(_rt) == 14 and _rt.isdigit():
            _qdate = "%s-%s-%s" % (_rt[:4], _rt[4:6], _rt[6:8])
    for r in rows:
        if not isinstance(r, (list, tuple)) or len(r) < 6:
            continue
        ts = _parse_time(r[0])
        if ts is None:
            continue
        try:
            o, c, h, low, vol = float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
        except (TypeError, ValueError):
            continue
        # 统一时间格式: 日线以上 YYYY-MM-DD, 分时线 YYYY-MM-DD HH:MM:00
        if timeframe in _daily_tfs:
            ts = ts[:10]
        elif len(ts) <= 8 and _qdate:
            # "09:45:00" → 用行情行日期补全
            ts = "%s %s" % (_qdate, ts[:8])
        else:
            try:
                _dt = datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")
                ts = _dt.strftime("%Y-%m-%d %H:%M") + ":00"
            except (ValueError, TypeError):
                ts = ts[:16] + ":00"
        out.append({
            "time": ts, "open": round(o, 4), "high": round(h, 4),
            "low": round(low, 4), "close": round(c, 4),
            # 单位因子判不出时置 None（2026-10-23 裁定：允许值是空的，
            # 不允许值是错误的）——见 _kline_vol_factor
            "volume": round(vol * vol_factor, 2) if vol_factor else None,
        })
    return out


# [并发常量] 最大并发线程数 — Coordinator.allocate_threads() 据此分配 worker。
# ⚠️ 请勿删除或随意修改: 此常量直接影响调度层线程分配，改错会导致请求过载或资源浪费。
# 选值依据: 腾讯HTTP接口，限流 min_interval=1.0s，6并发较稳健。
# 同步位置: source_config.py max_workers 需与此值保持一致。
MAX_CONCURRENCY = 6


# ================================================================
# volume 单位自适应判据（2026-10-23 事故修复）
# ================================================================
# ★ 腾讯 parts[6]（成交量）的单位**按板块不同**，不是全市场统一：
#     688/689（科创板）→ 返回"股"
#     其余板块        → 返回"手"
#   实测证据见只读探针 `tmp/probe_flow_unit8_20261022.py`：
#     sh688787 parts[6]=8521555  == 日线量 8,521,555（股）
#     sh600519 parts[6]=42491    == 日线量 4,249,133 / 100（手）
#   历史代码无条件 `vol * 100` ⇒ 科创板被二次放大 100 倍（2026-10-22 事故：
#   688787 实时快照 volume 逐拍在 852 万与 8.29 亿之间跳变，资金流模块据此
#   算出主力净额 1349 亿）。
#
# 判据（不按板块硬编码，腾讯将来改口径也能自适应）:
#   parts[37] = 成交额（万元） ⇒ 每股均价 = amount / vol
#     - vol 已是"股"  ⇒ amount / vol ≈ last        ⇒ ratio ≈ 1
#     - vol 是  "手"  ⇒ amount / vol ≈ last × 100  ⇒ ratio ≈ 100
#   分界取 1 与 100 的几何中点（实测 688787 ratio=1.01、600519 ratio=99.5，
#   二分度极高，不会误判）。
#
# ★ 单位无法判定时**返回 None，不猜**（2026-10-23 用户裁定：provider 层
#   "允许值是空的，但不允许值是错误的"）。历史代码的 `vol * 100` 兜底正是
#   错误值的来源：判不出来时它按"手"处理，对科创板就变成 100 倍的错值，
#   且下游无从分辨"没数据"与"数据错了"。宁可让下游拿不到成交量，
#   也不能给它一个会被累加进资金流的错数。
_VOL_UNIT_RATIO_MID = 10.0


def _volume_to_shares(vol: float, amount_wan: float, last: float) -> Optional[float]:
    """把腾讯 parts[6] 归一化为"股"。

    Args:
        vol:        parts[6] 原始值（单位随板块而变）
        amount_wan: parts[37] 成交额（万元）；缺失/为 0 表示判据不可用
        last:       现价 parts[3]，用于反推单位

    Returns:
        成交量（股）；**判据不可用（缺成交额、零量、零价）时返回 None**。
        调用方须按"缺失"处理，不要自行回落到任何猜测值。
    """
    if vol <= 0 or last <= 0 or amount_wan <= 0:
        return None
    ratio = (amount_wan * 10000.0) / vol / last
    if ratio < _VOL_UNIT_RATIO_MID:
        return vol
    return vol * 100


def _kline_vol_factor(quote_row: Optional[list]) -> Optional[float]:
    """整段K线的 volume 单位因子（1.0=上游已"股"，100.0=上游"手"，None=判不出）。

    为什么要整段判一次而不是逐 bar 判:
      - fqkline 日线行 len=6 [date,o,c,h,l,vol]、mkline 分钟行也不含成交额
        （实测 2026-12-02），单行拿不到 _volume_to_shares 所需的 amount 判据；
      - 同一标的同一上游的单位口径整段一致，用同响应的 qt 实时行情行
        （parts[6]量 + parts[37]额万 + parts[3]价）判定一次即可，
        所有 bars 共用同一因子。

    判不出（qt 缺失/停牌零量/缺成交额）⇒ 返回 None，volume 置 None，
    **不回落到 ×100 猜测**（2026-10-23 裁定：允许值是空的，但不允许值是错误的；
    历史无条件 ×100 正是 2026-10-22 科创板事故的根源）。
    """
    if not isinstance(quote_row, (list, tuple)) or len(quote_row) <= 37:
        return None
    try:
        vol = float(quote_row[6] or 0)
        last = float(quote_row[3] or 0)
        amount_wan = float(quote_row[37] or 0)
    except (TypeError, ValueError):
        return None
    if vol <= 0 or last <= 0 or amount_wan <= 0:
        return None
    ratio = (amount_wan * 10000.0) / vol / last
    return 1.0 if ratio < _VOL_UNIT_RATIO_MID else 100.0


@register(priority=10)
class TencentDataSource:
    """
    腾讯财经数据源 — A股首选数据源（priority=10）。

    能力:
      - K线: 全周期（分钟/日/周），通过 mkline 和 fqkline 两个API
      - 行情: 单只实时行情（qt.gtimg.cn）
      - 批量行情: 单次HTTP获取多只（最多500只/批）
      - 全市场行情: 多批次拼接（每批500只，通过东财获取代码列表）
      - 港股: 支持港股K线和行情

    线程安全性:
      - 实例方法无状态，线程安全
      - 通过 get_tencent_limiter() 进行全局限流
    """

    name = "tencent"
    priority = 10
    max_concurrency = MAX_CONCURRENCY
    min_interval = 1.0
    jitter_min = 0.5
    jitter_max = 1.5

    capabilities = {
        "kline": True,
        "kline_priority": 15,
        "kline_tf": {"1m", "5m", "15m", "30m", "1H", "1D", "1W"},
        "kline_batch": True,
        "quote": True,
        "quote_priority": 10,
        "batch_quote": True,
        "batch_quote_priority": 10,
        "hk": True,
        "markets": {"CNStock", "HKStock"},
    }

    def fetch_kline(
        self, code: str, timeframe: str = "1D", count: int = 300,
        timeout: int = 10,
        start_date: str = "", end_date: str = "",
    ) -> Dict[str, Any]:
        if start_date:
            from app.data_sources.provider import calc_kline_count
            count = calc_kline_count(timeframe, start_date, end_date)

        c = _lower(to_tencent_code(code))
        if not c:
            return {}

        endpoint, tc_tf = _TF_MAP.get(timeframe, (None, None))
        if not endpoint:
            return {}

        if endpoint == "mkline":
            url = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
            # 实测(2026-10): 带 count 的 param（sh600519,m15,30）返回 0 行，
            # 去掉 count（sh600519,m15）返回全量。取全量后本地截断，失败再退回带 count。
            params = {"param": f"{c},{tc_tf}"}
            resp = requests.get(
                url, headers=get_request_headers(referer=_tc_kline_referers.next()),
                params=params, timeout=timeout,
            )
        else:
            # fqkline 原生支持日期范围: param=code,period,start,end,count,adj
            sd = start_date if start_date else ""
            ed = end_date if end_date else ""
            # adj: "qfq"=前复权, "hfq"=后复权, ""=不复权
            params = {"param": f"{c},{tc_tf},{sd},{ed},{int(count)},"}
            resp = _fetch_fqkline(params, timeout)

        if resp.status_code == 501:
            logger.debug("[tencent] %s %s HTTP 501 (WAF拦截)，跳过该源", timeframe, c)
            return {}
        if resp.status_code != 200:
            logger.warning("[tencent] %s %s HTTP %s", timeframe, c, resp.status_code)
            return {}

        try:
            data = resp.json()
        except Exception:
            logger.warning("[tencent] %s %s JSON解析失败, body前100字: %s", timeframe, c, (resp.text or "")[:100])
            return {}

        if not isinstance(data, dict) or int(data.get("code", 0)) != 0:
            return {}

        root = (data.get("data") or {}).get(c)
        if not isinstance(root, dict):
            logger.warning("[tencent] %s %s root不是dict, data.keys=%s", timeframe, c, list((data.get("data") or {}).keys()))
            return {}

        rows = None
        if endpoint == "mkline":
            rows = root.get(tc_tf)
            if not rows:
                params = {"param": f"{c},{tc_tf},{int(count)}"}
                resp = requests.get(
                    url, headers=get_request_headers(referer=_tc_kline_referers.next()),
                    params=params, timeout=timeout,
                )
                try:
                    data = resp.json()
                    root = (data.get("data") or {}).get(c)
                    rows = (root or {}).get(tc_tf)
                except Exception:
                    rows = None
        else:
            # fqkline 返回的 key 随 adj 变化:
            #   adj="qfq" → "qfqday", adj="hfq" → "hfqday", adj="" → "day"
            adj_key = tc_tf
            arr = root.get(adj_key)
            if isinstance(arr, list) and arr:
                rows = arr
            if rows is None:
                # 兜底: 按后缀匹配
                for k, v in root.items():
                    if isinstance(v, list) and v and str(k).lower().endswith(tc_tf):
                        rows = v
                        break

        # 无 bar 是正常业务分支（停牌/退市/新股上市前：root 有 "day" 但为空 list，
        # 后缀匹配也命中不了 ⇒ rows 仍是 None）。不判空会让 _rows_to_dicts(None)
        # 抛 TypeError，被协助层当成"源失败"计进熔断（830799 实测必现）。
        if not rows:
            return {}
        bars = _rows_to_dicts(rows, timeframe,
                              quote_row=root.get("qt", {}).get(c)
                              if isinstance(root.get("qt"), dict) else None,
                              vol_factor=_kline_vol_factor(
                                  root.get("qt", {}).get(c)
                                  if isinstance(root.get("qt"), dict) else None))
        if not bars:
            return {}
        # mkline 取的是全量，按 count 截断（保留最新 count 根）
        if endpoint == "mkline" and count and len(bars) > int(count):
            bars = bars[-int(count):]
        return {"bars": bars, "count": len(bars)}

    def fetch_ticker(self, code: str, timeout: int = 8) -> Optional[Dict[str, Any]]:
        c = _lower(to_tencent_code(code))
        if not c:
            return None

        get_tencent_limiter().wait()
        resp = requests.get(
            f"https://qt.gtimg.cn/q={c}",
            headers=get_request_headers(referer=_tc_quote_referers.next()),
            timeout=timeout,
        )
        try:
            resp.encoding = "gbk"
        except Exception:
            pass

        text = (resp.text or "").strip()
        if not text or "~" not in text:
            return None

        try:
            start = text.index('="') + 2
            end = text.rindex('"')
            parts = text[start:end].split("~")
        except Exception:
            return None

        if len(parts) < 6:
            return None

        def _f(i, d=0.0):
            try:
                return float(parts[i]) if i < len(parts) and parts[i] else d
            except Exception:
                return d

        last, prev = _f(3), _f(4)
        chg = round(last - prev, 4) if prev else 0
        vol = _f(6)
        amount_wan = _f(37, None)
        raw_time = parts[30].strip() if len(parts) > 30 and parts[30] else ""
        time_str = ""
        if len(raw_time) == 14 and raw_time.isdigit():
            time_str = f"{raw_time[:4]}-{raw_time[4:6]}-{raw_time[6:8]} {raw_time[8:10]}:{raw_time[10:12]}:{raw_time[12:14]}"
        return {
            "last": last, "change": chg,
            "changePercent": round(chg / prev * 100, 2) if prev else 0,
            "high": _f(33, last), "low": _f(34, last),
            "open": _f(5) or last, "previousClose": prev,
            "volume": _volume_to_shares(vol, _f(37), last), "time": time_str,
            "amount": round(amount_wan * 10000, 2) if amount_wan is not None else None,
            "amount_unit": "元",
            "name": (parts[1] or "").strip(),
            "symbol": (parts[2] or "").strip(),
        }

    def fetch_batch_quotes(self, codes: List[str], timeout: int = 10) -> Dict[str, Dict[str, Any]]:
        if not codes:
            return {}
        lowered = [_lower(to_tencent_code(c)) for c in codes if c]
        if not lowered:
            return {}

        batch_size = 500
        batches = [lowered[i:i + batch_size] for i in range(0, len(lowered), batch_size)]

        if len(batches) <= 1:
            # 只有 1 批，直接串行，没必要开线程池
            result: Dict[str, Dict[str, Any]] = {}
            self._fetch_single_quote_batch(batches[0], result, timeout)
            return result

        # 多批并发
        import concurrent.futures
        result: Dict[str, Dict[str, Any]] = {}
        lock = threading.Lock()
        max_workers = min(len(batches), 5)

        def _fetch_batch(batch):
            local: Dict[str, Dict[str, Any]] = {}
            self._fetch_single_quote_batch(batch, local, timeout)
            if local:
                with lock:
                    result.update(local)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(_fetch_batch, b) for b in batches]
            concurrent.futures.wait(futures, timeout=timeout + 5)

        return result

    def _fetch_single_quote_batch(
        self, batch: List[str], result: Dict[str, Dict[str, Any]], timeout: int
    ):
        """单批次行情请求（内部辅助，供并发调用）"""
        get_tencent_limiter().wait()
        try:
            resp = requests.get(
                f"https://qt.gtimg.cn/q={','.join(batch)}",
                headers=get_request_headers(referer=_tc_quote_referers.next()),
                timeout=timeout,
            )
            resp.encoding = "gbk"
        except Exception:
            return

        for line in (resp.text or "").strip().split("\n"):
            line = line.strip().rstrip(";")
            if "=" not in line or '""' in line:
                continue
            try:
                var_name, data = line.split("=", 1)
                parts = data.strip('"').split("~")
                if len(parts) < 6 or not parts[1]:
                    continue
                # 精确提取响应里的代码（var_name 形如 v_sh600519），
                # 避免子串匹配造成的误关联与 O(批×行) 扫描
                resp_code = var_name.split("_", 1)[1].strip().lower() if "_" in var_name else ""
                for c in batch:
                    if c == resp_code or (not resp_code and c in var_name):
                        last = float(parts[3]) if parts[3] else 0
                        if last <= 0:
                            # 停牌/无报价：跳过该代码，不能 break ——
                            # break 会连带丢掉同一响应行里其余代码的行情
                            continue
                        prev = float(parts[4]) if parts[4] else 0
                        chg = round(last - prev, 4) if prev else 0
                        vol = float(parts[6]) if len(parts) > 6 and parts[6] else 0
                        # parts[37] = 成交额（万元），用于反推 parts[6] 的单位
                        # （详见 `_volume_to_shares`：科创板返回"股"，其余板块返回"手"）
                        _amt_wan = 0.0
                        _amount = None
                        if len(parts) > 37 and parts[37]:
                            try:
                                _amt_wan = float(parts[37])
                                _amount = round(_amt_wan * 10000, 2)
                            except (TypeError, ValueError):
                                _amt_wan = 0.0
                        raw_time = parts[30].strip() if len(parts) > 30 and parts[30] else ""
                        # 统一格式: "20260510150000" → "2026-05-10 15:00:00"
                        time_str = ""
                        if len(raw_time) == 14 and raw_time.isdigit():
                            time_str = f"{raw_time[:4]}-{raw_time[4:6]}-{raw_time[6:8]} {raw_time[8:10]}:{raw_time[10:12]}:{raw_time[12:14]}"
                        result[c] = {
                            "last": last, "change": chg,
                            "changePercent": round(chg / prev * 100, 2) if prev else 0,
                            "high": float(parts[33]) if len(parts) > 33 and parts[33] else last,
                            "low": float(parts[34]) if len(parts) > 34 and parts[34] else last,
                            "open": float(parts[5]) if parts[5] else last,
                            "previousClose": prev,
                            "volume": _volume_to_shares(vol, _amt_wan, last),
                            "amount": _amount, "amount_unit": "元",
                            "time": time_str,
                            "name": parts[1].strip(),
                            "symbol": parts[2].strip(),
                        }
                        break
            except Exception:
                continue

