# -*- coding: utf-8 -*-
"""accuracy_baseline —— 系统准确率基线的物化与盘后自动刷新（工作流1，2027-01-01）。

## 为什么需要这个模块
盘后 `auto_evaluate` 每天刷新 `qd_agent_evaluation_outcomes` 的 verdict——**原始数据是活的**，
但「准确率基线」从未被物化成快照：所有准确率数字都靠临时脚本按需查原始表，跑完就过时，
无法看趋势、无法被卡片/决策消费、「可治的病」分析也无法自动跟随最新数据。

本模块把基线算出来落盘，挂进 `maintenance` daily job（`auto_evaluate` 之后），让基线
成为**盘后自动刷新的单一真源**。

## 口径（严格对齐 `evaluation_store.recompute_experience_stats` 的胜率定义）
  · 数据源 = `qd_agent_evaluation_outcomes`（`canonical=TRUE`，学习面的真值表）
  · `win_rate = hits / (hits + misses)`   ← partial / undecidable / empty **不计入分母**
  · 同时给两个对照口径：`含 partial 折半`、`undecidable 算 miss`，避免单一数字误导

## 产物（`app/agent/data/metrics/`——持久化运行产物目录，随 agent 子项目迁移）
  · `accuracy_baseline.json`   —— 最新快照（每次 refresh 原子整写覆盖）
  · `accuracy_baseline.jsonl`  —— 按 refresh 追加的历史行（看趋势，`append_jsonl` 加锁不丢行）

  放 `data/` 不放 `tmp/`：基线是要跨重启/发版保留、按日留痕看趋势的持久化产物，
  与 `data/evidence`、`data/pairs` 同类；`tmp/` 是可丢弃的临时区（metrics.py 的
  提智日更 JSONL 暂留 tmp/，属他人既有代码，不在本次范围）。

## 契约
  · `compute()` 只算不落盘；`refresh()` 算 + 落盘；`read_latest()` 给消费方读快照。
  · **fail-soft 绝不阻断主链**：DB 不可用 / 单列缺失 → 返回带 `error` 键的 dict，不抛；
    每个维度独立 try，一个坏维度不毁整份报告。外层 maintenance 也有 try/except 兜底。
  · **只在 `app/agent` 内读写**（遵守约束 14：不改动 agent 目录外文件、无需 migration）。
  · 总开关 `QD_ACCURACY_BASELINE=off` 可停算（fail-open：停了也不影响其它 job）。
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..paths import metrics_dir

logger = logging.getLogger(__name__)

_METRICS_DIR = metrics_dir()
_SNAPSHOT = _METRICS_DIR / "accuracy_baseline.json"
_HISTORY = _METRICS_DIR / "accuracy_baseline.jsonl"

# 对照口径用到的 verdict 标签（与 DB 实际枚举一致；错拼只会让该桶为 0，不报错）
_V_HIT = "hit"
_V_MISS = "miss"
_V_PARTIAL = "partial"
_V_UNDEC = "undecidable"


# ─────────────────────────── DB（惰性 import，可 monkeypatch）───────────────────────────

def _db():
    """惰性取 DB 连接（同 evaluation_store._db 口径，测试可 monkeypatch）。"""
    from app.utils.db import get_db_connection
    return get_db_connection()


def _enabled() -> bool:
    return (os.getenv("QD_ACCURACY_BASELINE", "on") or "on").strip().lower() != "off"


# ─────────────────────────── 计算辅助 ───────────────────────────

def _rate(hits: int, misses: int) -> Optional[float]:
    d = hits + misses
    return round(hits / d, 4) if d else None


def _rows(cur, sql: str, params=None) -> List[Dict[str, Any]]:
    cur.execute(sql, params or ())
    return [dict(r) for r in cur.fetchall()]


def _verdict_breakdown(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """rows: [{verdict, cnt}] → 总体口径汇总（主口径 + 两个对照口径）。"""
    tot = sum(int(r.get("cnt") or 0) for r in rows)
    hits = sum(int(r.get("cnt") or 0) for r in rows if r.get("verdict") == _V_HIT)
    misses = sum(int(r.get("cnt") or 0) for r in rows if r.get("verdict") == _V_MISS)
    partials = sum(int(r.get("cnt") or 0) for r in rows if r.get("verdict") == _V_PARTIAL)
    undec = sum(int(r.get("cnt") or 0) for r in rows if r.get("verdict") == _V_UNDEC)
    empty = sum(int(r.get("cnt") or 0) for r in rows if (r.get("verdict") or "") == "")
    return {
        "total": tot, "hit": hits, "miss": misses, "partial": partials,
        "undecidable": undec, "empty": empty,
        "win_rate": _rate(hits, misses),
        "win_rate_partial_half": _rate(hits + partials * 0.5, misses + partials * 0.5),
        "win_rate_undec_as_miss": _rate(hits, misses + undec),
    }


def _dim_breakdown(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """维度分解行（含 dim/hit/miss/partial/undecidable/empty/total）→ {dim_key: 汇总}。"""
    out: Dict[str, Any] = {}
    for r in rows:
        key = str(r.get("dim") if r.get("dim") not in (None, "") else "(空)")
        hits, misses, partials, undec, empty = (
            int(r.get("hit") or 0), int(r.get("miss") or 0),
            int(r.get("partial") or 0), int(r.get("undecidable") or 0),
            int(r.get("empty") or 0))
        # 空桶与「消失样本」计数：分类合计若 < total，说明有行未被任何 FILTER 命中
        # （典型根因：verdict 为 NULL —— SQL 里 NULL='' 为 NULL，不进任何 FILTER）。
        total = int(r.get("total") or hits + misses + partials + undec + empty)
        unclassified = total - (hits + misses + partials + undec + empty)
        if unclassified:
            logger.warning("[accuracy_baseline] 维度 %s 有 %d 行未落入任何 verdict 分类（疑 verdict 为 NULL，"
                           "或新增了未登记的 verdict 值）", key, unclassified)
        out[key] = {
            "total": total,
            "hit": hits, "miss": misses, "partial": partials,
            "undecidable": undec, "empty": empty,
            "unclassified": unclassified,
            "win_rate": _rate(hits, misses),
        }
    return out


# ─────────────────────────── 主计算 ───────────────────────────

# 公共聚合片段（outcomes 侧）—— 所有维度共享，口径一致
# empty 用 coalesce(verdict,'') 而非 verdict=''：该列定义为 VARCHAR(24) 可空无默认
# （evaluation_store.py 建表），SQL 里 NULL = '' 结果为 NULL（非 TRUE），
# 故 FILTER (WHERE o.verdict='') 会把 NULL 行漏掉，而 count(*) 仍计入它们
# ⇒ 各维度 total > 分类合计，且总体口径（Python 侧 `(v or "") == ""`）与各维度对不上。
# evaluation_store.py 自身已用 COALESCE(verdict,'') 处理同类问题，此处与之统一。
_AGG = ("count(*) FILTER (WHERE o.verdict='hit') AS hit, "
        "count(*) FILTER (WHERE o.verdict='miss') AS miss, "
        "count(*) FILTER (WHERE o.verdict='partial') AS partial, "
        "count(*) FILTER (WHERE o.verdict='undecidable') AS undecidable, "
        "count(*) FILTER (WHERE coalesce(o.verdict,'')='') AS empty, count(*) AS total")

_BASE_O = "FROM qd_agent_evaluation_outcomes o WHERE o.canonical = TRUE"
_BASE_C = ("FROM qd_agent_evaluation_outcomes o "
           "JOIN qd_agent_claims c ON c.id = o.claim_id "
           "WHERE o.canonical = TRUE")


def compute() -> Dict[str, Any]:
    """计算准确率基线快照（只读 DB，不落盘）。

    DB 不可用或总开关关闭 → 返回带 ``error`` / ``skipped`` 键的 dict，不抛。
    """
    if not _enabled():
        return {"skipped": "QD_ACCURACY_BASELINE=off"}
    report: Dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "as_of_date": time.strftime("%Y-%m-%d"),
        "version": 1,
    }
    try:
        with _db() as conn:
            cur = conn.cursor()

            # 0. 数据源健康：表行数
            try:
                counts = {}
                for t in ["qd_agent_evaluation_outcomes", "qd_agent_resolutions",
                          "qd_agent_claims", "qd_agent_traces"]:
                    cur.execute(f"SELECT count(*) c FROM {t}")
                    counts[t] = int(dict(cur.fetchone())["c"])
                report["row_counts"] = counts
            except Exception as e:  # noqa: BLE001
                report["row_counts"] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}

            # canonical 分布（确认数据源健康）
            try:
                cur.execute("""
                    SELECT canonical, count(*) c FROM qd_agent_evaluation_outcomes
                     GROUP BY canonical ORDER BY canonical
                """)
                report["canonical_distribution"] = {
                    str(r["canonical"]): r["c"] for r in (dict(x) for x in cur.fetchall())}
            except Exception as e:  # noqa: BLE001
                report["canonical_distribution"] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}

            # 1. 主表：canonical=TRUE 总体
            try:
                rows = _rows(cur, f"""
                    SELECT verdict, count(*) cnt {_BASE_O} GROUP BY verdict ORDER BY cnt DESC
                """)
                report["overall"] = _verdict_breakdown(rows)
            except Exception as e:  # noqa: BLE001
                report["overall"] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}

            # 2. 维度分解（每个 fail-soft：单列缺失不毁整份报告）
            def _safe(key: str, sql: str) -> None:
                try:
                    report[key] = _dim_breakdown(_rows(cur, sql))
                except Exception as e:  # noqa: BLE001
                    report[key] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}

            _safe("by_domain", f"SELECT coalesce(o.domain,'(空)') AS dim, {_AGG} {_BASE_O} GROUP BY o.domain ORDER BY total DESC")
            _safe("by_claim_type", f"SELECT coalesce(c.claim_type,'(空)') AS dim, {_AGG} {_BASE_C} GROUP BY c.claim_type ORDER BY total DESC")
            _safe("by_horizon", f"SELECT coalesce(c.horizon,'(空)') AS dim, {_AGG} {_BASE_C} GROUP BY c.horizon ORDER BY dim")
            _safe("by_subject_kind", f"SELECT coalesce(c.subject_kind,'(空)') AS dim, {_AGG} {_BASE_C} GROUP BY c.subject_kind ORDER BY total DESC")
            _safe("by_model", f"SELECT coalesce(o.model_name,'(空)') AS dim, {_AGG} {_BASE_O} GROUP BY o.model_name ORDER BY total DESC")

            # 3. 月度趋势（按 resolved_at 月份）
            try:
                trend = _rows(cur, f"""
                    SELECT to_char(date_trunc('month', o.resolved_at), 'YYYY-MM') AS dim,
                           count(*) FILTER (WHERE o.verdict='hit') AS hit,
                           count(*) FILTER (WHERE o.verdict='miss') AS miss,
                           count(*) FILTER (WHERE o.verdict='partial') AS partial,
                           count(*) AS total
                      {_BASE_O} AND o.resolved_at IS NOT NULL
                     GROUP BY 1 ORDER BY 1
                """)
                report["monthly_trend"] = [
                    {"month": r["dim"], "total": int(r["total"] or 0),
                     "hit": int(r["hit"] or 0), "miss": int(r["miss"] or 0),
                     "partial": int(r["partial"] or 0),
                     "win_rate": _rate(int(r["hit"] or 0), int(r["miss"] or 0))}
                    for r in trend
                ]
            except Exception as e:  # noqa: BLE001
                report["monthly_trend"] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}

            # 4. 概率校准：predicted_probability 十分位 → 实际 hit 率（验过度自信）
            try:
                cal = _rows(cur, f"""
                    SELECT width_bucket(o.predicted_probability, 0, 1.0001, 10) AS bucket,
                           count(*) AS total,
                           count(*) FILTER (WHERE o.verdict='hit') AS hit,
                           count(*) FILTER (WHERE o.verdict='miss') AS miss,
                           avg(o.predicted_probability) AS avg_pred,
                           avg(o.brier_score) AS avg_brier
                      {_BASE_O} AND o.predicted_probability IS NOT NULL
                            AND o.verdict IN ('hit','miss')
                     GROUP BY bucket ORDER BY bucket
                """)
                buckets = []
                for r in cal:
                    b = int(r["bucket"] or 0)
                    lo, hi = (b - 1) / 10, b / 10
                    n = int(r["total"] or 0)
                    hit = int(r["hit"] or 0)
                    actual = round(hit / n, 4) if n else None
                    avg_pred = round(float(r["avg_pred"] or 0), 4)
                    buckets.append({
                        "bucket": f"[{lo:.1f},{hi:.1f})", "n": n,
                        "avg_predicted": avg_pred, "actual_hit_rate": actual,
                        "gap_pred_minus_actual": (round(avg_pred - actual, 4)
                                                  if actual is not None else None),
                        "avg_brier": (round(float(r["avg_brier"]), 4)
                                      if r["avg_brier"] is not None else None),
                    })
                report["calibration_buckets"] = buckets
            except Exception as e:  # noqa: BLE001
                report["calibration_buckets"] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}

            # 5. 数据健康对账：resolutions 有多少未进 outcomes（判定丢失监测）
            try:
                recon = _rows(cur, """
                    SELECT
                      (SELECT count(*) FROM qd_agent_resolutions) AS res_total,
                      (SELECT count(*) FROM qd_agent_resolutions r
                        WHERE NOT EXISTS (SELECT 1 FROM qd_agent_evaluation_outcomes o
                                           WHERE o.claim_id = r.claim_id)) AS res_not_in_outcomes,
                      (SELECT count(*) FROM qd_agent_evaluation_outcomes WHERE canonical=TRUE) AS out_canonical,
                      (SELECT count(DISTINCT claim_id) FROM qd_agent_evaluation_outcomes
                        WHERE canonical=TRUE) AS out_canonical_claims
                """)[0]
                report["reconciliation"] = {k: int(v or 0) for k, v in recon.items()}
            except Exception as e:  # noqa: BLE001
                report["reconciliation"] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}

            # 6. 未成熟（pending）claim 状态分布
            try:
                cur.execute("SELECT status, count(*) c FROM qd_agent_claims GROUP BY status ORDER BY c DESC")
                report["claim_status"] = {
                    str(r["status"]): r["c"] for r in (dict(x) for x in cur.fetchall())}
            except Exception as e:  # noqa: BLE001
                report["claim_status"] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}

    except Exception as e:  # noqa: BLE001 —— 顶层兜底：DB 不可用也不抛给 maintenance
        report["error"] = f"{type(e).__name__}: {str(e)[:200]}"
        logger.warning("[accuracy_baseline] compute 失败(fail-soft): %s", report["error"])

    return report


# ─────────────────────────── 落盘 ───────────────────────────

def _atomic_write_json(path: Path, obj: Dict[str, Any]) -> None:
    """同目录 tmp + fsync + os.replace（崩溃不留半文件；与 jsonl_io.write_jsonl_atomic 同思路）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(obj, ensure_ascii=False, indent=2, default=str)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass


def refresh() -> Dict[str, Any]:
    """compute() + 落盘（快照原子整写 + 历史 jsonl 追加）。返回快照 dict。

    供 maintenance daily job 调用；失败不抛（返回带 error 的 dict），绝不阻断主链。
    """
    report = compute()
    if report.get("skipped") or report.get("error"):
        # 不写盘：停算或失败都不留半成品快照（消费方读不到最新 = 读上一份好的）
        return report
    try:
        _atomic_write_json(_SNAPSHOT, report)
        # 历史行：只记关键摘要（趋势用），不整行复制快照（避免 jsonl 膨胀）
        overall = report.get("overall") or {}
        history_row = {
            "ts": report.get("generated_at"),
            "as_of_date": report.get("as_of_date"),
            "overall_win_rate": overall.get("win_rate"),
            "overall_n": overall.get("total"),
            "overall_hit": overall.get("hit"),
            "overall_miss": overall.get("miss"),
            "calibration_n": sum(b.get("n") or 0 for b in report.get("calibration_buckets") or []
                                 if isinstance(b, dict)),
            "res_not_in_outcomes": (report.get("reconciliation") or {}).get("res_not_in_outcomes"),
            "pending_claims": (report.get("claim_status") or {}).get("pending"),
        }
        from ..utils.jsonl_io import append_jsonl
        append_jsonl(_HISTORY, [history_row])
        logger.info(
            "[accuracy_baseline] 基线已刷新: win_rate=%s n=%s (hit=%s miss=%s) "
            "res_not_in_outcomes=%s",
            overall.get("win_rate"), overall.get("total"),
            overall.get("hit"), overall.get("miss"),
            (report.get("reconciliation") or {}).get("res_not_in_outcomes"))
    except Exception as e:  # noqa: BLE001
        report["persist_error"] = f"{type(e).__name__}: {str(e)[:200]}"
        logger.warning("[accuracy_baseline] 落盘失败(fail-soft): %s", report["persist_error"])
    return report


# ─────────────────────────── 消费方读 ───────────────────────────

def read_latest() -> Dict[str, Any]:
    """消费方用：读最新快照。文件不存在/坏 → {}（调用方按缺省处理，不冒充数据）。"""
    try:
        if not _SNAPSHOT.is_file():
            return {}
        return json.loads(_SNAPSHOT.read_text(encoding="utf-8"))
    except Exception:
        return {}


def read_history(days: int = 30) -> List[Dict[str, Any]]:
    """消费方用：最近 N 天历史基线行（同 metrics.read_daily 截尾口径）。"""
    try:
        from ..utils.jsonl_io import read_jsonl
        rows = read_jsonl(_HISTORY)
    except Exception:
        return []
    try:
        from datetime import datetime, timedelta
        cutoff = datetime.now() - timedelta(days=max(1, int(days or 0)))
        kept = []
        for row in rows:
            try:
                dt = datetime.strptime(str((row or {}).get("ts") or ""), "%Y-%m-%dT%H:%M:%S")
            except Exception:
                kept.append(row)
                continue
            if dt >= cutoff:
                kept.append(row)
        return kept[-2000:]
    except Exception:
        return rows[-2000:]


# 暴露产物路径（脚本/测试可定位）
SNAPSHOT_PATH = _SNAPSHOT
HISTORY_PATH = _HISTORY
