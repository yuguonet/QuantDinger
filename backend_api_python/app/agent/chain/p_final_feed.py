# -*- coding: utf-8 -*-
"""p_final_feed — 补上校准闭环的**最后一条腿**：p_final → qd_agent_weights（S1，2026-12-10）

## 断在哪（接线前的样子）

`c3p.run_for_decision → aggregator.record_pair → calib_feed → β → p_final` 这条条件
校准链只把 `p_final` 记进 pair JSONL（`data/pairs/*.jsonl`），**没有任何运行时代码
把它接回选择权重** ⇒ 权重反馈链里「calibration」这条腿是哑的（审计 S1）。`weight_feed`
的 `layer='domain'`（realized 命中率）是唯一生效的那条腿，p_final 从没影响过任何选择。

## 本模块做什么

`p_final` 是「claim 方向正确的**校准后概率**」。把它和 claim 的真实判定（resolution
的 `y ∈ [0,1]`）配对，按 **domain** 聚合出**校准质量**：

    brier = mean((p_final − y)²)          ← 越低越好（误差平方）
    brier_base = mean((p_base  − y)²)     ← 对照臂：条件化到底有没有降低误差

慢调写入 `qd_agent_weights(layer='domain_calib')`，供 `chain/weight_hints` 在规划
提示处消费（校准偏差大的域 → 提示放宽置信度、多给不确定性说明）。

## ★ 为什么不复用 weight_feed 的 'domain' 层（关键：不双计）

`weight_feed` 的 `layer='domain'` 是 **realized 命中率**（拿 y 直接算胜率）；
本条腿衡量的是**预测本身的校准质量**（p_final 与 y 的 Brier 误差），是 win_rate
抓不到的**另一个维度**——同样命中率高，但「概率幅度忽高忽低」的域 Brier 会很差。
两者写**各自的层、互不覆盖**（沿用 weight_feed 模块头定下的「两条产线各写各的层」）。
把 p_final 硬塞进 'domain' 会与已生效的命中率信号双计、且冲击 weight_feed 的
「一 claim 一票」守卫口径 —— 故新开一层，不动 weight_feed。

## 口径（与 calib_feed 对齐，避免分叉）

· **horizon 只收 `calib_feed.horizon()`（默认 T+1）**：`p_base` 是**次日**上涨概率
  （`predict_next_day`），拿 T+3 判定算 Brier 是口径错配（尺子量错）。
· **y 走 `calib_feed._latest_score_by_claim`**（G24 一 claim 一票，全仓唯一口径），
  本模块**不另写**去重/计分，防口径漂移。
· **不过滤 degraded**：降级样本（缺证伪条件）的 `p_final == p_base`，仍是**真实预测**
  （p_base 照算了），是校准误差的合法样本；校准质量要问的是「所有做过的预测准不准」，
  不是「条件化有没有生效」（后者是 calib_feed β 拟合的事，那边才排除 degraded）。

## 失败一律 fail-open

DB 不通 / pair 文件缺失 / 样本不足 ⇒ 返回空、不写库（**不产生假数据**）。
与 weight_feed / calib_feed 同款：旁路失败绝不能带崩盘后评估主线。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_LAYER = "domain_calib"


def enabled() -> bool:
    """总开关 `QD_PFINAL_ENABLED`（默认开）。关掉 ⇒ `feed()` 直接返回 disabled。"""
    return str(os.getenv("QD_PFINAL_ENABLED", "1")).strip().lower() not in (
        "0", "false", "no", "off", "")


def min_samples() -> int:
    """每域最小样本（低于此只跳过不写，防小样本 Brier 噪声入库）。"""
    try:
        return max(1, int(os.getenv("QD_PFINAL_MIN_SAMPLES", "5") or 5))
    except (TypeError, ValueError):
        return 5


def _as_float(v: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if f == f and f not in (float("inf"), float("-inf")) else default


def _as_int(v: Any) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


#  读：两个数据源（薄封装，便于单测整体替换 —— patch 本模块属性即可）
def _load_pairs() -> List[Dict[str, Any]]:
    from . import aggregator as _agg
    return list(_agg.load_pairs() or [])


def _load_resolutions() -> List[Dict[str, Any]]:
    from . import account_store as _as
    return list(_as.load_latest_resolutions() or [])


def _claim_domains(claim_ids: List[int]) -> Dict[int, str]:
    """claim_id → domain（走 qd_agent_claims JOIN qd_agent_decisions，与 weight_feed 同源）。

    fail-open：DB 不可达 ⇒ 返回空（下游 join 不到就自然跳过，不产生假数据）。
    """
    ids = sorted({int(i) for i in claim_ids if i is not None})
    if not ids:
        return {}
    try:
        from app.utils.db import get_db_connection
    except ImportError:
        return {}
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()          # ★ RealDictRow：必须 row['k']
            cur.execute(
                "SELECT c.id AS claim_id, d.domain AS domain "
                "FROM qd_agent_claims c "
                "JOIN qd_agent_decisions d ON d.id = c.decision_id "
                "WHERE c.id = ANY(%s)", (ids,))
            rows = cur.fetchall() or []
            cur.close()
        return {int(r["claim_id"]): str(r["domain"])
                for r in rows if r.get("claim_id") is not None and r.get("domain")}
    except Exception as e:
        logger.debug("[p_final_feed] 读 claim→domain 失败(返回空): %s: %s",
                     type(e).__name__, e)
        return {}


#  纯函数：JOIN → 样本
def build_calib_samples(pairs: Optional[List[Dict[str, Any]]],
                        scores: Optional[Dict[int, float]],
                        horizon_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    """pair × resolution(y) → 校准样本（纯函数，可离线测）。

    ★ `p_final` 与 `p_base` 都要在 [0,1]：p_base 缺/越界 = 无对照臂（假数据，丢）；
      p_final 缺 = 没有可评估的预测（丢）。y 来自 `scores`（G24 唯一口径）。
    ★ horizon 必须等于 `calib_feed.horizon()`（p_base 是次日概率）——口径错配不收。
    ★ **不过滤 degraded**（见模块头：降级样本 p_final==p_base 仍是真实预测）。
    """
    from . import calib_feed as _cfd
    hz = _cfd._norm_horizon(horizon_filter or _cfd.horizon())
    out: List[Dict[str, Any]] = []
    for p in pairs or []:
        cid = _as_int(p.get("claim_id"))
        if cid is None or not scores or cid not in scores:
            continue
        ex = p.get("extra") or {}
        if _cfd._norm_horizon(ex.get("horizon")) != hz:
            continue
        pf = _as_float(p.get("p_final"))
        pb = _as_float(p.get("p_base"))
        if pf is None or not (0.0 <= pf <= 1.0):
            continue
        if pb is None or not (0.0 < pb < 1.0):
            continue                      # 无对照臂 ⇒ 不是"降级数据"，是假数据
        out.append({"claim_id": cid, "p_final": float(pf),
                    "p_base": float(pb), "y": float(scores[cid])})
    return out


#  纯函数：样本 → 域级校准质量
def aggregate_by_domain(samples: Optional[List[Dict[str, Any]]],
                        domains: Optional[Dict[int, str]]) -> List[Dict[str, Any]]:
    """按 domain 聚合 Brier 校准误差（纯函数）。

    Returns:
        [{"domain","n","mean_p_final","mean_y","brier","brier_base"}, ...]
        brier      = mean((p_final − y)²)     本链衡量对象
        brier_base = mean((p_base  − y)²)     对照臂（条件化是否降低了误差）
        edge       = brier_base − brier        >0 表示条件化确有增益（仅供审计）
    """
    dom_map = domains or {}
    acc: Dict[str, Dict[str, Any]] = {}
    for s in samples or []:
        dom = dom_map.get(s.get("claim_id"))
        if not dom:
            continue
        a = acc.setdefault(str(dom), {"n": 0, "sum_pf": 0.0, "sum_y": 0.0,
                                      "sum_f2": 0.0, "sum_b2": 0.0})
        pf, pb, y = s["p_final"], s["p_base"], s["y"]
        a["n"] += 1
        a["sum_pf"] += pf
        a["sum_y"] += y
        a["sum_f2"] += (pf - y) ** 2
        a["sum_b2"] += (pb - y) ** 2
    out: List[Dict[str, Any]] = []
    for dom, a in acc.items():
        n = a["n"]
        if n <= 0:
            continue
        brier = a["sum_f2"] / n
        brier_base = a["sum_b2"] / n
        out.append({
            "domain": dom, "n": n,
            "mean_p_final": round(a["sum_pf"] / n, 4),
            "mean_y": round(a["sum_y"] / n, 4),
            "brier": round(brier, 4),
            "brier_base": round(brier_base, 4),
            "edge": round(brier_base - brier, 4),
        })
    return out


def collect_domain_calib() -> List[Dict[str, Any]]:
    """IO 版：读 pair + resolution → 域级校准质量（异常一律 fail-open 返回空）。"""
    try:
        pairs = _load_pairs()
        from . import calib_feed as _cfd
        scores = _cfd._latest_score_by_claim(_load_resolutions())
        samples = build_calib_samples(pairs, scores)
        ids = [s["claim_id"] for s in samples]
        domains = _claim_domains(ids)
        return aggregate_by_domain(samples, domains)
    except Exception as e:
        logger.warning("[p_final_feed] 聚合失败: %s: %s", type(e).__name__, e)
        return []


def feed(dry_run: bool = False) -> Dict[str, Any]:
    """把域级校准质量慢调写入 qd_agent_weights(layer='domain_calib')。

    weight 存**可靠度** = max(0, 1 − brier)：Brier 越低（校准越好）则可靠度越高，
    可直接与 weight_hints 的阈值（`skill_brewer.LOW_WEIGHT_THRESHOLD`）比较——
    可靠度 < 阈值 ⇔ Brier 偏高 ⇔ 该域预测校准偏差大。win_rate 存 mean_y（真实胜率，
    供审计对照）。样本 < `min_samples()` 的域只跳过不写（防小样本噪声入库）。

    Returns:
        {"scanned":N, "updated":{dom:{...}}, "skipped":[...], "would_update":[...](dry_run)}
    """
    out: Dict[str, Any] = {"scanned": 0, "updated": {}, "skipped": []}
    if not enabled():
        out["reason"] = "disabled"
        return out
    stats = collect_domain_calib()
    out["scanned"] = len(stats)
    if dry_run:
        out["would_update"] = stats
        return out
    if not stats:
        return out
    th = min_samples()
    try:
        from app.utils.db import get_db_connection
    except ImportError:
        return out
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            for s in stats:
                dom, n = s["domain"], int(s["n"])
                brier = float(s["brier"])
                mean_y = float(s["mean_y"])
                if n < th:
                    out["skipped"].append({"domain": dom, "n": n,
                                           "reason": f"样本 < {th}，只记账不写"})
                    continue
                reliability = round(max(0.0, min(1.0, 1.0 - brier)), 4)
                # ★ 无 id 列 ⇒ 游标兼容层会擅自补 RETURNING id，必须自带 RETURNING
                cur.execute(
                    """
                    INSERT INTO qd_agent_weights
                        (layer, name, skill_name, weight, win_rate, sample_count,
                         last_updated)
                    VALUES (%s, %s, NULL, %s, %s, %s, NOW())
                    ON CONFLICT (layer, name, COALESCE(skill_name, '')) DO UPDATE
                       SET weight = %s,
                           win_rate = %s,
                           sample_count = %s,
                           last_updated = NOW()
                    RETURNING name
                    """,
                    (_LAYER, dom, reliability, mean_y, n,
                     reliability, mean_y, n))
                cur.fetchone()
                out["updated"][dom] = {"n": n, "brier": brier,
                                       "brier_base": s["brier_base"],
                                       "reliability": reliability}
            conn.commit()
            cur.close()
    except Exception as e:
        logger.warning("[p_final_feed] 写入失败: %s: %s", type(e).__name__, e)
    return out
