# -*- coding: utf-8 -*-
"""eltdx provider 族公共适配层 —— 客户端 / 代码归一 / 字段换算。

定位：只放 provider / provider_index / provider_tape 三个目录**共用**的适配逻辑，
不碰取数编排（dispatch）、不碰 SQL（screen_query）、不 import market_cn。

关键设计点:
  1. 建连实测 0.06s、单请求 0.02~0.03s ⇒ 每次调用新建短连接，
     不做单例/保活线程（mootdx 那套非 daemon 心跳线程问题随之消失）。
  2. 阈值走 env：QD_ELTDX_TIMEOUT / QD_ELTDX_POOL_SIZE（与 eltdx_auction.py 同名同义），
     本文件不硬编码可调阈值。
  3. volume 统一取 volume_wire_value（**股**），与 kline_1m / kline_index_5m 库表口径一致；
     volume_raw 是压缩字段，禁止直接使用。volume_lots 仅用于需要"手"的行情契约。
  4. bar_time 固定 'start'：实测 1m 全日 240 根标 09:31..15:00、指数 5m 末根 15:00，
     与库内标签逐根一致；'end' 整体 +1min 且末根落 15:01，会破坏既有口径。
  5. 代码归一：个股裸码按首位补 sh/sz；指数必须经 index_code() 走 split_index_code，
     裸 000001 在 eltdx 会落到深市平安银行。

易错点:
  - 行情契约 volume=股（eltdx total_hand=手，需 ×100）；
    指数行情契约 volume=手（total_hand 直接用）——两者不同，勿统一。
  - 名称接口：eltdx 报价不带 name，按需从 codes 表惰性查并缓存，查不到返回空串（不臆造）。
"""
from __future__ import annotations

import os
import threading
from typing import Any, Dict, List, Optional, Tuple

from app.utils.logger import get_logger

logger = get_logger(__name__)

_NAME_LOCK = threading.Lock()
_NAME_CACHE: Dict[str, str] = {}
_NAMES_LOADED: set = set()

_LOT_TO_SHARES = 100.0


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def timeout() -> float:
    return max(1.0, _env_float("QD_ELTDX_TIMEOUT", 8.0))


def pool_size() -> int:
    return max(1, _env_int("QD_ELTDX_POOL_SIZE", 4))


def depth_batch_size() -> int:
    """quotes.get_depth 单次代码数上限（实测 100 OK / 101 ValueError）。

    原生 0x0547 硬上限 100，协调层按 500 只一批下发，故由 provider 分片；
    env 可下调但不可上调（超过 100 必抛错），避免误配把整批打废。
    """
    return max(1, min(100, _env_int("QD_ELTDX_DEPTH_BATCH", 100)))


def new_client():
    """建一个 eltdx 客户端（调用方用 with 上下文关闭）。"""
    from eltdx import TdxClient
    return TdxClient(timeout=timeout(), pool_size=pool_size(), probe_hosts=False)


def stock_code(code: str) -> Tuple[str, str]:
    """个股代码 → (eltdx 全码 'sh600519', 6 位裸码 '600519')。"""
    c = str(code or "").strip().lower()
    if "." in c:
        base, _, sfx = c.partition(".")
        if sfx in ("sh", "ss", "sz", "bj"):
            c = ("sh" if sfx == "ss" else sfx) + base.strip()
    if len(c) > 2 and c[:2] in ("sh", "sz", "bj") and c[2:].isdigit():
        return c, c[2:]
    digits = "".join(ch for ch in c if ch.isdigit())[-6:]
    if not digits:
        return c, c
    prefix = "sh" if digits[0] == "6" else ("bj" if digits[0] in ("4", "8", "9") else "sz")
    return prefix + digits, digits


def index_code(code: str) -> str:
    """指数代码 → eltdx 全码；交易所判定复用 provider_index 全族唯一入口。"""
    from app.data_sources.normalizer import split_index_code

    base, market = split_index_code(code)
    if not base:
        return str(code or "").strip().lower()
    return ("sh" if market == "SH" else "sz" if market == "SZ" else market.lower()) + base


def bar_rows(page: Any) -> List[Dict[str, Any]]:
    """eltdx KlineSeries → 统一 bar 行（time 去时区、volume=股）。

    保留 up_count/down_count（指数分钟包实测有值）供上层按需透传；
    amount 为元，与库表/下游一致。
    """
    from eltdx import to_jsonable

    data = to_jsonable(page) or {}
    out = []
    for b in data.get("bars") or []:
        t = str(b.get("time") or "")
        t = t[:19].replace("T", " ")
        if not t:
            continue
        row: Dict[str, Any] = {
            "time": t,
            "open": float(b.get("open") or 0),
            "high": float(b.get("high") or 0),
            "low": float(b.get("low") or 0),
            "close": float(b.get("close") or 0),
            "volume": float(b.get("volume_wire_value") or 0),
            "amount": float(b.get("amount") or 0),
        }
        for k in ("up_count", "down_count"):
            if b.get(k) is not None:
                row[k] = int(b[k])
        out.append(row)
    return out


def shares_from_hand(hand: Any) -> float:
    """行情契约：eltdx total_hand(手) → 股。"""
    try:
        return round(float(hand or 0) * _LOT_TO_SHARES, 2)
    except (TypeError, ValueError):
        return 0.0


def tick_direction(side: Any) -> str:
    """eltdx side(buy/sell/neutral/status_N) → tape 契约 buy_sell('0'/'1'/'2')。

    status_N（如盘后固定价格 status_5）无买卖方向语义，归中性并保留 status_raw，
    不臆造主动买/卖。
    """
    s = str(side or "").lower()
    if s == "buy":
        return "0"
    if s == "sell":
        return "1"
    return "2"


def code_name(code: str, cli=None) -> str:
    """按需从 eltdx 代码表取名称（进程内缓存）；查不到返回空串。

    eltdx 报价结构不带 name；codes 表按交易所分页，首次查全量后缓存。
    只在真的需要名称时调用，避免短请求背上代码表开销。
    """
    full, symbol = stock_code(code)
    market = full[:2]
    with _NAME_LOCK:
        if symbol in _NAME_CACHE:
            return _NAME_CACHE[symbol]
        if market not in _NAMES_LOADED and cli is not None:
            try:
                from eltdx import to_jsonable
                for rec in to_jsonable(cli.codes.all(market)) or []:
                    c = str(rec.get("code") or "")
                    n = str(rec.get("name") or "")
                    if c and n:
                        _NAME_CACHE[c] = n
            except Exception as e:
                logger.debug("[eltdx] 代码表 %s 取名称失败: %s", market, e)
            _NAMES_LOADED.add(market)
        return _NAME_CACHE.get(symbol, "")
