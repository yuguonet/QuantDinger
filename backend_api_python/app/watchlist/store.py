# -*- coding: utf-8 -*-
"""app/watchlist/store.py — `qd_watchlist_label` 的**唯一读写出口**（全仓唯一 SQL 处）

常驻断言（方案 §10）：
  - `qd_watchlist_label` 的 SQL/字符串使用应集中于本文件（其它模块不得直写/直读该表；
    迁移 SQL 与 docstring 说明除外，见审计报告：仓内未落地自动 grep 闸门）
  - 本文件**不 import** `app.agent.*` / `app.market_cn.auto.*`

表结构由 `migrations/qd_watchlist_label.sql` 建立（建表入口唯一），本文件**不建表**。
写路径只有两条：`upsert_system`（grade=1，只由 job/compute 调用）与 `upsert_submitted`
（grade=2/3，只由 submit 调用）；`UNIQUE (market, symbol, trade_date, source)` 保证
system 的 upsert **物理上不可能**改到 auto/agent 的行（方案 §3.2 结构性落地）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)

#: 表名常量（本文件是唯一使用处）
TABLE = "qd_watchlist_label"

_SELECT_COLS = ("market, symbol, trade_date, source, grade, score, score_version, "
                "supports, resistances, extras, facts_asof, expires_at, created_at, updated_at")


def _as_dict(v: Any) -> Any:
    """psycopg2 对 JSONB 一般已解成 dict/list，但文本型驱动会回字符串 —— 统一兜底。"""
    if isinstance(v, (dict, list)) or v is None:
        return v
    if isinstance(v, (bytes, bytearray)):
        v = v.decode("utf-8")
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return None
    return None


def _iso(v: Any) -> Any:
    """时间戳 → ISO 字符串。**必须在 store 边界做掉**：Flask 对 `date`/`datetime`
    默认序列化成 HTTP-date（`Wed, 23 Sep 2026 00:00:00 GMT`），前端不可用。"""
    if v is None or isinstance(v, str):
        return v
    if hasattr(v, "isoformat"):
        return v.isoformat(sep=" ") if hasattr(v, "hour") else v.isoformat()
    return v


def _row_to_dict(r: Any) -> Dict[str, Any]:
    d = dict(r)
    for k in ("supports", "resistances", "extras"):
        d[k] = _as_dict(d.get(k))
    if d.get("score") is not None:
        d["score"] = float(d["score"])          # NUMERIC → Decimal，JSON 要数字
    if d.get("trade_date") is not None:
        d["trade_date"] = _iso(d["trade_date"])[:10]
    for k in ("facts_asof", "expires_at", "created_at", "updated_at"):
        if k in d:
            d[k] = _iso(d[k])
    return d


# ═══════════════════════════════════════════════════════════════════
# 写
# ═══════════════════════════════════════════════════════════════════

#: 本表所有时间列（`facts_asof` / `expires_at` / `created_at` / `updated_at`）统一语义 =
#: **市场本地时间（Asia/Shanghai）的 naive 值**，且**只有一个时钟来源 = `_now()`**。
#: ⚠️ 禁用 SQL `NOW()`：库会话 TimeZone=UTC，`NOW()` 比应用本地时钟早 8 小时；
#: 读路径（`api._is_expired` / `render.trading_age_days`）用的是 Python 本地时钟 ⇒
#: 两钟并存会让"已失效 / 未更新天数"在本地 00:00~08:00 内出现分歧。
def _now() -> datetime:
    """本表时间列的唯一时钟（市场本地）。"""
    return datetime.now()


_UPSERT = f"""
INSERT INTO {TABLE}
    (market, symbol, trade_date, source, grade, score, score_version,
     supports, resistances, extras, facts_asof, expires_at, created_at, updated_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s, %s)
ON CONFLICT (market, symbol, trade_date, source) DO UPDATE SET
    grade         = EXCLUDED.grade,
    score         = EXCLUDED.score,
    score_version = EXCLUDED.score_version,
    supports      = EXCLUDED.supports,
    resistances   = EXCLUDED.resistances,
    extras        = EXCLUDED.extras,
    facts_asof    = EXCLUDED.facts_asof,
    expires_at    = EXCLUDED.expires_at,
    updated_at    = EXCLUDED.updated_at
"""


def _upsert(cur, *, market: str, symbol: str, trade_date: str, source: str, grade: int,
            score: Optional[float], score_version: Optional[int],
            supports: Any, resistances: Any, extras: Any,
            facts_asof: Optional[datetime], expires_at: Optional[datetime]) -> None:
    ts = _now()                      # created_at / updated_at 同一次取值 ⇒ 同行同钟
    cur.execute(_UPSERT, (
        market, symbol, trade_date, source, grade, score, score_version,
        json.dumps(supports, ensure_ascii=False),
        json.dumps(resistances, ensure_ascii=False),
        json.dumps(extras, ensure_ascii=False),
        facts_asof, expires_at, ts, ts,
    ))


def upsert_system(batch: Sequence[Dict[str, Any]]) -> int:
    """批量写 system（grade=1）事实。**只触碰 source='system' 的行**（由 UNIQUE 键保证）。

    单票失败不阻断整批（方案 §4.3）：每票用 SAVEPOINT 隔离，失败只回滚该票，
    不影响同事务里已成功的其它票；返回**实际成功写入且最终提交**的行数。
    """
    if not batch:
        return 0
    ok = 0
    with get_db_connection() as db:
        cur = db.cursor()
        for it in batch:
            try:
                cur.execute("SAVEPOINT qwl_upsert_one")
                _upsert(
                    cur,
                    market=it["market"], symbol=it["symbol"], trade_date=it["trade_date"],
                    source="system", grade=1,
                    score=it.get("score"), score_version=it.get("score_version"),
                    supports=it.get("supports") or [], resistances=it.get("resistances") or [],
                    extras=it.get("extras") or [], facts_asof=it.get("facts_asof"),
                    expires_at=it.get("expires_at"),
                )
                cur.execute("RELEASE SAVEPOINT qwl_upsert_one")
                ok += 1
            except Exception as e:  # 单票不阻断整批（只回滚本票）
                try:
                    cur.execute("ROLLBACK TO SAVEPOINT qwl_upsert_one")
                    cur.execute("RELEASE SAVEPOINT qwl_upsert_one")
                except Exception:
                    # 保存点本身不可用（如连接已坏）⇒ 交外层事务统一回滚
                    raise
                logger.warning("[label] system upsert 失败 %s/%s: %s",
                               it.get("market"), it.get("symbol"), e)
        db.commit()
        cur.close()
    return ok


def upsert_submitted(*, source: str, market: str, symbol: str, trade_date: str, grade: int,
                     score: Optional[float], score_version: Optional[int],
                     supports: Any, resistances: Any, extras: Any,
                     facts_asof: Optional[datetime] = None,
                     expires_at: Optional[datetime] = None) -> None:
    """上级（agent/auto）唯一写路径。`grade` 由 model.GRADE_TABLE 映射后传入，不接受外部伪造。"""
    with get_db_connection() as db:
        cur = db.cursor()
        _upsert(cur, market=market, symbol=symbol, trade_date=trade_date, source=source,
                grade=grade, score=score, score_version=score_version,
                supports=supports, resistances=resistances, extras=extras,
                facts_asof=facts_asof, expires_at=expires_at)
        db.commit()
        cur.close()


# ═══════════════════════════════════════════════════════════════════
# 读
# ═══════════════════════════════════════════════════════════════════

def fetch_candidates(pairs: Sequence[Tuple[str, str]], asof: str) -> List[Dict[str, Any]]:
    """一次取出这些票的候选行（**每票每来源只取最新一行**），含已失效行。

    与方案 §3.3 示例 SQL 的两处差异（均已声明，理由记录在案）：
      1. `DISTINCT ON (market, symbol, source)` —— 否则表按日快照会**无界增长**
         （`ttl_days=None` 的每日提交让 1 票 1 年就上千行）；取每来源最新一行后，
         行数恒为 **票数 × 来源数(≤3)**，与历史长度无关，同时保留"同级取新"语义。
      2. 失效过滤**下沉到 Python** —— 行数既然只有 票数×来源，代价可忽略，
         且**免费获得 `stale` 诊断**（哪一级已失效、失效多久）。

    外层再按 `grade DESC, created_at DESC` 排序 ⇒ Python 侧取第一个未失效的即为
    「等级择高 + 同级取新」。
    """
    if not pairs:
        return []
    markets = [p[0] for p in pairs]
    symbols = [p[1] for p in pairs]
    sql = f"""
        SELECT * FROM (
            SELECT DISTINCT ON (market, symbol, source) {_SELECT_COLS}
            FROM {TABLE}
            WHERE (market, symbol) IN (SELECT * FROM UNNEST(%s::text[], %s::text[]))
              AND trade_date <= %s
            ORDER BY market, symbol, source, trade_date DESC, created_at DESC
        ) t
        ORDER BY market, symbol, grade DESC, created_at DESC
    """
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(sql, (markets, symbols, asof))
        rows = cur.fetchall() or []
        cur.close()
    return [_row_to_dict(r) for r in rows]


def fetch_expired_by_grade(asof: str, *, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """已失效（`expires_at <= now`）的**高级**行（排除 system）—— 供每日 job 接管统计（§3.3）。

    ⚠️ 与 `fetch_candidates` 同口径：每票每来源只取最新一行（DISTINCT ON），否则
    表按日快照会把 `expires_at <= now` 的历史行全部捞出来（按日累积、重复计数）。
    ⚠️ 过期比较**必须用 Python 传入的同一个时钟**（默认 `datetime.now()`），不能用 SQL `NOW()`：
    本表的时间列是 `timestamp without time zone`，而库会话 TimeZone=UTC，
    于是 `NOW()` 比应用本地时钟**早 8 小时**；读路径（`api._is_expired`）用的是本地 `datetime.now()`。
    """
    sql = f"""
        SELECT market, symbol, source, grade, trade_date, expires_at, updated_at FROM (
            SELECT DISTINCT ON (market, symbol, source)
                   market, symbol, source, grade, trade_date, expires_at, updated_at
            FROM {TABLE}
            WHERE trade_date <= %s AND source <> 'system'
            ORDER BY market, symbol, source, trade_date DESC, created_at DESC
        ) t
        WHERE expires_at IS NOT NULL AND expires_at <= %s
        ORDER BY expires_at DESC
    """
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(sql, (asof, now or _now()))
        rows = cur.fetchall() or []
        cur.close()
    return [dict(r) for r in rows]


def fetch_higher_grade_latest(*, now: Optional[datetime] = None,
                              asof: Optional[str] = None) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """每票当前**最高等级的未失效**行（供接管统计与年龄展示）。

    - `asof` 给出时只取 `trade_date <= asof` 的行（与 `fetch_expired_by_grade` 同口径，
      历史回放时不会把未来日期的行算成 active）；
    - 同级取新：`trade_date DESC` 优先于 `created_at DESC`（与 `fetch_candidates` 一致）。
    ⚠️ 过期比较走 Python 时钟，不用 SQL `NOW()`（否则差 8 小时）。
    """
    order = ("market, symbol, grade DESC, trade_date DESC, created_at DESC")
    where = "source <> 'system' AND (expires_at IS NULL OR expires_at > %s)"
    params: List[Any] = [now or _now()]
    if asof:
        where += " AND trade_date <= %s"
        params.append(asof)
    sql = f"""
        SELECT DISTINCT ON (market, symbol)
               market, symbol, source, grade, trade_date, expires_at, updated_at
        FROM {TABLE}
        WHERE {where}
        ORDER BY {order}
    """
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(sql, tuple(params))
        rows = cur.fetchall() or []
        cur.close()
    return {(r["market"], r["symbol"]): dict(r) for r in rows}


# ═══════════════════════════════════════════════════════════════════
# 自选股范围（label 只通过 (market, symbol) 与 qd_watchlist 关联）
# ═══════════════════════════════════════════════════════════════════

def list_watchlist_symbols() -> List[Tuple[str, str]]:
    """自选股并集 `DISTINCT (market, symbol)`（所有用户，方案 §4.3）。**非全市场**。"""
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("SELECT DISTINCT market, symbol FROM qd_watchlist ORDER BY market, symbol")
        rows = cur.fetchall() or []
        cur.close()
    return [(r["market"], r["symbol"]) for r in rows]


def delete_orphan_labels() -> int:
    """删除所有不在 `qd_watchlist` 中的标签 —— 每日 job 兜底 + 移出自选联动清理。

    根因：label 表按 (market, symbol) 全局共享、不区分 user；历史遗留 / 移出自选后
    会产生"孤儿标签"（前端 `get_labels` 只读 watchlist 内、auto 单向写不回读 ⇒ 纯冗余），
    且让 `takeover_report` 的 scope 与 higher/expired 口径错配（接管率失真）。

    多用户安全：以**全用户** watchlist 并集为存活集，`NOT IN` 仅删真正孤儿，
    不会误删仍被其他用户持有的标的标签。
    """
    wl = list_watchlist_symbols()
    if not wl:
        # 自选全空 ⇒ 标签全为孤儿（极端情况），整表清空
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(f"DELETE FROM {TABLE}")
            n = cur.rowcount or 0
            db.commit()
            cur.close()
        return n
    placeholders = ",".join(["(%s,%s)"] * len(wl))
    params: List[Any] = []
    for mkt, sym in wl:
        params.extend([mkt, sym])
    sql = f"DELETE FROM {TABLE} WHERE (market, symbol) NOT IN ({placeholders})"
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(sql, params)
        n = cur.rowcount or 0
        db.commit()
        cur.close()
    return n


def delete_expired_labels(older_than_days: int = 30) -> int:
    """回收**已过期超过 `older_than_days` 天**的标签行（TTL 卫生，防表无限膨胀）。

    与 `delete_orphan_labels` 正交：
      - 孤儿清理管"标的是否在任意用户自选"（空间维度）；
      - 本函数管"过期多久"（时间维度）。

    背景：
      - `submit` 用 `ON CONFLICT DO UPDATE` **不删旧行**；auto/agent 标签是事件驱动、
        短 TTL（auto TTL=2 交易日），一旦标的离开活跃集便不再续期，过期行长期滞留，
        使 `qd_watchlist_label` 持续膨胀。
      - 前端 stale 段对"刚过期"的标签仍展示"策略N个交易日未更新"，有参考价值，
        故只回收**过期已久**（默认 >30 天）的行；近期过期的保留给 stale 显示，
        避免把"策略刚离场"误判成"系统一直自算"。

    ⚠️ 时间比较走 Python 时钟（同 `fetch_expired_by_grade`）：库会话 TimeZone=UTC，
    SQL `NOW()` 比本地早 8 小时，会与读路径的本地时钟分歧 ⇒ 用 `datetime.now() - timedelta`。
    """
    cutoff = datetime.now() - timedelta(days=older_than_days)
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"DELETE FROM {TABLE} WHERE expires_at IS NOT NULL AND expires_at < %s",
            (cutoff,),
        )
        n = cur.rowcount or 0
        db.commit()
        cur.close()
    return n


def list_user_rows(user_id: int, group_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """关系：某用户（可选某分组）的自选行 —— 供读路径的第 1 步。"""
    sql = ("SELECT id, market, symbol, name, group_name, sort_order FROM qd_watchlist "
           "WHERE user_id = %s")
    params: List[Any] = [user_id]
    if group_name:
        sql += " AND group_name = %s"
        params.append(group_name)
    sql += " ORDER BY COALESCE(sort_order, 1000000) ASC, id DESC"
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(sql, tuple(params))
        rows = cur.fetchall() or []
        cur.close()
    return [dict(r) for r in rows]
