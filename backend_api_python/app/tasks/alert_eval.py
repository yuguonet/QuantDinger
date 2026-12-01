# -*- coding: utf-8 -*-
"""
alert_eval.py — 告警条件求值器（L1 确定性层，零 LLM 成本）

作用：结构化告警条件 `{"symbol","field","op","value"}` 的确定性判定。
     自 `app/agent/cron/alert_eval.py` 迁入 app/tasks（执行机摘出）。
     worker 的条件求值管线对「结构化单子句」条件默认走本模块；
     表达式 DSL / 指标类条件由 B 工作流经 components.register_condition_eval 注入。

为什么必须有这一层：cron 只解决 when（何时检查），解决不了 what（检查什么）。
"到 1650 提醒我"的 1650 是**参数**——没有本层就只能每 5 分钟唤醒 LLM 问
"到了吗"（成本最差解）。判定纪律：**不可判定 ⇒ 不命中 + 显式 error，绝不猜**。

关键设计 / 坑点（本文件修的缺陷，编号见 cron模块缺陷审计_20261128.md）：
  · M6：快照查询加**当日日期过滤 + 新鲜度阈值**。旧 SQL 是全表最新一行，
    早盘可能拿昨日收盘价/采集器停摆后的陈旧行情触发假告警。现在：
    ① SQL 只取当日（CST）的行；② 返回行若超过 QD_ALERT_SNAP_MAX_AGE_SEC
    （默认 900s）按"无有效快照"处理 ⇒ evaluate 返回不可判定 error。
    ⚠ 这是**点状修复**：设计 §13.4 的数据质量闸（DataQualityGate）是 B 工作流
    的全局机制（components.register_data_quality_gate），落地后新鲜度/自洽性/
    源健康统一由闸裁决，本处的阈值检查并入该闸（接口已预留，勿在此扩展成
    第二套质量判定）。
  · L9：阈值/快照值必须 **math.isfinite**——NaN 比较恒 False 会让告警永不触发
    且永不报错（叠加 H1 后任务永驻），inf 同理。
  · 字段字典只开放 realtime_snapshot 当日最后一拍的行情列（零计算成本、单位
    可靠）；技术指标不开放（要现场算 K 线，成本高口径易漂移）。
  · 条件结构是**单子句**（复合结构无调用方，不为"看着全面"预留成本）。

来源：OpenClaw assistant / 后端A·多形态任务调度 P0 / 2026-11-28
（迁自 app/agent/cron/alert_eval.py，原作者告警模式 2026-10-23 一系）
"""
from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

#: 快照新鲜度阈值（秒）：超过即视为陈旧/采集器停摆，按"不可判定"处理（M6）
SNAP_MAX_AGE_SEC = int(os.getenv("QD_ALERT_SNAP_MAX_AGE_SEC", "900"))

TZ_CN = timezone(timedelta(hours=8))

# ── 字段字典：可引用参数白名单（同时是 SQL 列名白名单，防注入）──
#   与 realtime_snapshot 表列名一致（"last"/"previousClose" 是 PG 保留字）
FIELDS: Dict[str, str] = {
    "last": "现价",
    "open": "今开",
    "high": "最高",
    "low": "最低",
    "previousClose": "昨收",
    "changePercent": "涨跌幅(%)",
    "volume": "累计成交量(股)",
}

_OPS = {
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}


def _parse_ts(v) -> Optional[datetime]:
    """快照 time 列 → aware datetime（naive 按 CST 补正）；解析不了返回 None。"""
    if isinstance(v, datetime):
        return v.replace(tzinfo=TZ_CN) if v.tzinfo is None else v
    if isinstance(v, str):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(v, fmt).replace(tzinfo=TZ_CN)
            except ValueError:
                continue
    return None


def _fetch_snapshot(symbol: str) -> Optional[Dict[str, Any]]:
    """取指定标的**当日最后一拍**快照（M6：当日过滤 + 新鲜度阈值）。

    Returns:
        字段字典；无当日数据/超龄/查询失败一律 None（由上层转成显式 error，不猜）。

    ⚠ 新鲜度与当日过滤是数据质量闸（设计 §13.4）的首个消费点；B 工作流的
    DataQualityGate 落地后本检查并入全局闸，勿再各自造轮子。
    """
    if not symbol:
        return None
    cols = ", ".join(f'"{c}"' for c in FIELDS)
    today_start = datetime.now(TZ_CN).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        from app.utils.db_market import get_market_db_manager

        pool = get_market_db_manager()._get_pool("CNStock")
        with pool.connection() as conn:
            with conn.cursor() as cur:
                # ① 当日过滤：realtime_snapshot 不保证每日清空，隔日行不得参与判定
                cur.execute(
                    f'SELECT {cols}, time FROM "realtime_snapshot" '
                    "WHERE symbol = %s AND time >= %s ORDER BY time DESC LIMIT 1",
                    (symbol, today_start),
                )
                row = cur.fetchone()
        if row is None:
            return None
        # psycopg2 游标返回 tuple —— 必须按位置映射回字段名
        out: Dict[str, Any] = {}
        for i, name in enumerate(FIELDS):
            out[name] = row[i]
        out["time"] = row[len(FIELDS)]
        # ② 新鲜度阈值：陈旧行按"无有效快照"处理（宁可漏触发不假触发）
        ts = _parse_ts(out.get("time"))
        if ts is not None and (datetime.now(TZ_CN) - ts).total_seconds() > SNAP_MAX_AGE_SEC:
            return None
        return out
    except Exception:
        # 不吞：交由上层统一转成 error（此处不 log 是因为调用方会记账）
        raise


def _eval_one(field: str, op: str, raw_val: Any,
              actual: Dict[str, Any]) -> Dict[str, Any]:
    """求值单条子句。非法/缺值/非有限数 → ok=False 且带 reason，绝不默认通过。"""
    field = str(field or "").strip()
    op = str(op or "").strip()

    if field not in FIELDS:
        return {"ok": False, "field": field, "op": op, "value": raw_val,
                "actual": None, "reason": f"未知字段（可用: {sorted(FIELDS)}）"}
    if op not in _OPS:
        return {"ok": False, "field": field, "op": op, "value": raw_val,
                "actual": None, "reason": f"未知运算符（可用: {sorted(_OPS)}）"}
    if raw_val is None:
        return {"ok": False, "field": field, "op": op, "value": raw_val,
                "actual": None, "reason": "缺少阈值 value"}

    cur_val = actual.get(field)
    if cur_val is None:
        return {"ok": False, "field": field, "op": op, "value": raw_val,
                "actual": None, "reason": f"快照无该字段值（{field} 为 NULL）"}
    try:
        cur_f = float(cur_val)
        thr_f = float(raw_val)
    except (TypeError, ValueError):
        return {"ok": False, "field": field, "op": op, "value": raw_val,
                "actual": cur_val, "reason": "值无法转为数值比较"}
    # L9：NaN/inf 比较语义反直觉（NaN 恒 False ⇒ 告警永不触发且不报错）
    if not math.isfinite(thr_f):
        return {"ok": False, "field": field, "op": op, "value": raw_val,
                "actual": cur_f, "reason": "阈值必须是有限数值（nan/inf 拒绝）"}
    if not math.isfinite(cur_f):
        return {"ok": False, "field": field, "op": op, "value": raw_val,
                "actual": cur_val, "reason": "快照值非有限数（疑似坏点）"}

    return {"ok": bool(_OPS[op](cur_f, thr_f)), "field": field, "op": op,
            "value": thr_f, "actual": cur_f, "reason": None}


def evaluate(condition: Dict[str, Any]) -> Dict[str, Any]:
    """对一条告警条件求值。

    Args:
        condition: 单子句结构
            {"symbol": "600519", "field": "last", "op": "<=", "value": 1650}
            缺任一 ⇒ 非法（无法判定，返回 error 而非 hit=True）。

    Returns:
        {"hit": bool, "symbol": str, "check": {...}, "actual": {...},
         "snapshot_time": str, "error": str|None}
        出错时 hit 恒为 False 且 error 非空——**不猜**。
    """
    if not isinstance(condition, dict):
        return {"hit": False, "symbol": "", "check": {}, "actual": {},
                "error": "condition 必须是对象"}

    symbol = str(condition.get("symbol") or "").strip()
    field = condition.get("field")
    op = condition.get("op")
    value = condition.get("value")

    if not symbol:
        return {"hit": False, "symbol": "", "check": {}, "actual": {},
                "error": "缺少 symbol"}
    if not field or not op:
        return {"hit": False, "symbol": symbol, "check": {}, "actual": {},
                "error": "缺少 field/op（condition = {symbol, field, op, value}）"}

    try:
        snap = _fetch_snapshot(symbol)
    except Exception as e:                      # noqa: BLE001 — 如实转 error
        return {"hit": False, "symbol": symbol, "check": {}, "actual": {},
                "error": f"取快照失败: {type(e).__name__}: {e}"}
    if snap is None:
        return {"hit": False, "symbol": symbol, "check": {}, "actual": {},
                "error": f"realtime_snapshot 无 {symbol} 的当日有效快照"
                         f"（无数据/数据陈旧，新鲜度阈值 {SNAP_MAX_AGE_SEC}s）"}

    check = _eval_one(field, op, value, snap)
    if check.get("reason"):
        # 子句非法 ⇒ 条件不可信，判不命中（不猜）
        return {"hit": False, "symbol": symbol, "check": check,
                "actual": {k: snap.get(k) for k in FIELDS},
                "error": "条件含无法判定的子句: " + str(check.get("reason"))}

    return {
        "hit": bool(check.get("ok")),
        "symbol": symbol,
        "check": check,
        "actual": {k: snap.get(k) for k in FIELDS},
        "snapshot_time": str(snap.get("time") or ""),
        "error": None,
    }
