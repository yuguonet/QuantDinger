# -*- coding: utf-8 -*-
"""tail_eval —— 尾部事件概率的评估回路（2027-01-01）。

【为什么需要】`tail_model` 每天给全市场打「次日尾部大涨」概率（`predict_tail_prob` /
`select_tail_topk`），但**从来没有回路**：概率只进 `claims.probability_mentions` 做
交付对账，不进 `predicted.p`（那是方向 claim 的标定概率），也没有 Brier / 胜负判定。
没有回路 ⇒ 无法发现「模型变差了」也无法对照重训是否更好。

【最小回路（append-only 台账，不碰 DB）】
  1. `record()`  盘后对**最新已收盘日**跑 `tail_model.select_topk` → 落
     `data/metrics/tail_eval_pred.jsonl`（{as_of, code, prob, close, rank}），
     同一 as_of 只落一次（幂等）。
  2. `evaluate()` 对已落台账、且**次日 bar 已出现**的预测算实现事件
     （`next_close/close - 1 > 7%`，与 10 天对拍基线同口径）→ 落
     `data/metrics/tail_eval_outcome.jsonl`（含 brier=(prob−y)²）。
  3. `summarize()` 聚合：n / mean_brier / 实现率 / 预测均值 / 高概率桶（≥0.5）命中。
  4. `run_daily()` 盘后 job（经 `domain_packs.wiring` 的 `post_market_jobs` 注册，
     框架零改动）；env `QD_TAIL_EVAL_AUTO=0` 关闭。

【口径边界（与 `核查更正清单_20270101.md` §7 一致）】
  · 样本是 top_k=200 的「高概率头部」，不是全市场校准；
  · 事件只判 `next_close/close−1 > 7%`（未单独判 ST 5% 板幅）；
  · `probability_kind` 仍为 `tail_event`，**不进方向 Brier**（见
    `chain/probability_semantics.py`：`enters_brier(tail_event)=False`）；本模块的
    Brier 是尾部事件自己的误差度量。

【不变量】全部函数 fail-soft（读空/写失败只 warn 不抛）；台账文件路径锚定
`metrics_dir()`（env `QD_METRICS_DIR` 可覆盖），跨 CWD 不漂移。
"""
from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from ...log import logger
from ...paths import metrics_dir
from ...utils.jsonl_io import append_jsonl, read_jsonl

LABEL_THRESHOLD = 0.07          # next_close/close - 1 > 7%（与 10 天对拍基线同口径）
HIGH_PROB_BUCKET = 0.5
DEFAULT_TOP_K = 200


def _pred_path() -> Path:
    return metrics_dir() / "tail_eval_pred.jsonl"


def _outcome_path() -> Path:
    return metrics_dir() / "tail_eval_outcome.jsonl"


def _read(path: Path) -> List[Dict[str, Any]]:
    try:
        return read_jsonl(path)
    except Exception as exc:  # noqa: BLE001 —— 台账读失败按空处理（fail-soft）
        logger.warning("[tail_eval] 读台账失败 %s: %s", path, exc)
        return []


# ───────────────────────────── record ─────────────────────────────

def record(as_of: Optional[str] = None, top_k: int = DEFAULT_TOP_K) -> Dict[str, Any]:
    """盘后落一次 top-k 预测台账（同一 as_of 幂等跳过）。返回 {recorded, as_of, n}。"""
    try:
        from . import tail_model
        df, meta = tail_model.select_topk(as_of=as_of, top_k=int(top_k))
    except Exception as exc:  # noqa: BLE001 —— 数据/模型不可用 ⇒ 跳过（fail-soft）
        logger.warning("[tail_eval] record 跳过（取数失败）: %s: %s", type(exc).__name__, exc)
        return {"recorded": 0, "skipped": f"select_topk failed: {type(exc).__name__}: {exc}"}
    used = str(meta.get("as_of") or "")
    if not used:
        return {"recorded": 0, "skipped": "no as_of"}
    existing = {str(r.get("as_of") or "") for r in _read(_pred_path())}
    if used in existing:
        return {"recorded": 0, "as_of": used, "skipped": f"as_of {used} already recorded"}
    rows: List[Dict[str, Any]] = []
    for i in range(len(df)):
        r = df.iloc[i]
        rows.append({
            "as_of": used,
            "code": str(r["instrument"]),
            "prob": round(float(r["prob"]), 6),
            "close": round(float(r["close"]), 3),
            "rank": int(r["rank"]),
            "recorded_on": date.today().isoformat(),
        })
    if not rows:
        return {"recorded": 0, "as_of": used, "skipped": "empty predictions"}
    append_jsonl(_pred_path(), rows)
    logger.info("[tail_eval] recorded %d preds as_of=%s", len(rows), used)
    return {"recorded": len(rows), "as_of": used, "n": len(rows)}


# ──────────────────────────── evaluate ────────────────────────────

def _next_close_map(codes: Iterable[str], since: str) -> Dict[str, List[tuple]]:
    """取 codes 的 qfq 日线 → {code: [(date_str, close), ...]}（按日期升序）。"""
    from app.data_sources.screen_query import kline_batch_qfq
    code_list = [str(c) for c in codes if str(c).strip()]
    if not code_list:
        return {}
    batch = kline_batch_qfq(code_list, days=12, as_of=None)
    out: Dict[str, List[tuple]] = {}
    for code, bars in (batch.get("codes") or {}).items():
        seq = []
        for b in bars or []:
            d = str(b.get("date") or b.get("datetime") or "")[:10]
            c = b.get("close")
            if d and c is not None and d > since:
                try:
                    seq.append((d, float(c)))
                except (TypeError, ValueError):
                    continue
        seq.sort()
        if seq:
            out[str(code)] = seq
    return out


def evaluate(fetch: Optional[Callable[[Iterable[str], str], Dict[str, List[tuple]]]] = None
             ) -> Dict[str, Any]:
    """对已落台账且次日 bar 已出现的预测算实现事件 + Brier（幂等：已评的不重评）。

    Args:
        fetch: 可注入取数函数（测试用）；默认走 `kline_batch_qfq`。
    """
    preds = _read(_pred_path())
    if not preds:
        return {"evaluated": 0, "skipped": "no predictions"}
    done = {(str(r.get("as_of") or ""), str(r.get("code") or ""))
            for r in _read(_outcome_path())}
    today = date.today().isoformat()
    pending = [r for r in preds
               if r.get("as_of") and str(r["as_of"]) < today
               and (str(r["as_of"]), str(r.get("code") or "")) not in done]
    if not pending:
        return {"evaluated": 0, "skipped": "nothing pending"}

    _fetch = fetch or _next_close_map
    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for r in pending:
        by_day.setdefault(str(r["as_of"]), []).append(r)

    new_rows: List[Dict[str, Any]] = []
    for as_of, group in sorted(by_day.items()):
        try:
            nxt = _fetch([str(g.get("code") or "") for g in group], as_of)
        except Exception as exc:  # noqa: BLE001 —— 取数失败留待下次（fail-soft）
            logger.warning("[tail_eval] evaluate 取数失败 as_of=%s: %s: %s",
                           as_of, type(exc).__name__, exc)
            continue
        for g in group:
            code = str(g.get("code") or "")
            seq = (nxt or {}).get(code) or []
            if not seq:
                continue                      # 次日 bar 未出 ⇒ 下次再评
            next_date, next_close = seq[0]
            try:
                base = float(g.get("close"))
                prob = float(g.get("prob"))
                if base <= 0:
                    continue
                ret = next_close / base - 1.0
            except (TypeError, ValueError):
                continue
            y = 1.0 if ret > LABEL_THRESHOLD else 0.0
            new_rows.append({
                "as_of": as_of,
                "code": code,
                "prob": round(prob, 6),
                "close": round(base, 3),
                "next_date": next_date,
                "next_close": round(next_close, 3),
                "ret": round(ret, 6),
                "realized": y,
                "brier": round((prob - y) ** 2, 6),
                "evaluated_on": today,
            })
    if new_rows:
        append_jsonl(_outcome_path(), new_rows)
        logger.info("[tail_eval] evaluated %d outcomes", len(new_rows))
    return {"evaluated": len(new_rows), "pending": len(pending)}


# ──────────────────────────── summarize ───────────────────────────

def summarize(as_of: Optional[str] = None) -> Dict[str, Any]:
    """聚合评估结果：n / mean_brier / 实现率 / 预测均值 / 高概率桶命中 / 按日。"""
    rows = [r for r in _read(_outcome_path())
            if not as_of or str(r.get("as_of")) == str(as_of)]
    if not rows:
        return {"n": 0, "mean_brier": None, "realized_rate": None,
                "mean_prob": None, "high_bucket": {"n": 0, "hit_rate": None},
                "by_day": []}
    n = len(rows)
    mean_brier = sum(float(r.get("brier") or 0.0) for r in rows) / n
    realized = sum(float(r.get("realized") or 0.0) for r in rows) / n
    mean_prob = sum(float(r.get("prob") or 0.0) for r in rows) / n
    hi = [r for r in rows if float(r.get("prob") or 0.0) >= HIGH_PROB_BUCKET]
    hi_hit = (sum(float(r.get("realized") or 0.0) for r in hi) / len(hi)) if hi else None
    days: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        days.setdefault(str(r.get("as_of")), []).append(r)
    by_day = []
    for d, g in sorted(days.items()):
        by_day.append({
            "as_of": d, "n": len(g),
            "mean_prob": round(sum(float(x.get("prob") or 0.0) for x in g) / len(g), 4),
            "realized_rate": round(sum(float(x.get("realized") or 0.0) for x in g) / len(g), 4),
            "brier": round(sum(float(x.get("brier") or 0.0) for x in g) / len(g), 4),
        })
    return {
        "n": n,
        "mean_brier": round(mean_brier, 4),
        "realized_rate": round(realized, 4),
        "mean_prob": round(mean_prob, 4),
        "high_bucket": {"n": len(hi),
                        "hit_rate": (round(hi_hit, 4) if hi_hit is not None else None)},
        "by_day": by_day,
    }


# ─────────────────────────── pipeline / job ───────────────────────────

def pipeline(as_of: Optional[str] = None, top_k: int = DEFAULT_TOP_K) -> Dict[str, Any]:
    """先评到期、再落当天台账；返回汇总（任何一步失败不影响另一步）。"""
    ev = evaluate()
    rec = record(as_of=as_of, top_k=top_k)
    return {"evaluate": ev, "record": rec, "summary": summarize()}


def run_daily() -> Dict[str, Any]:
    """maintenance 盘后 job 入口（`domain_packs.wiring.post_market_jobs` 注册）。

    门控：env `QD_TAIL_EVAL_AUTO=0` 关闭；非交易日跳过。同一天重复调用时
    `record` 按 as_of 幂等跳过（不重复写台账）。fail-soft：永不抛。
    """
    try:
        if (os.getenv("QD_TAIL_EVAL_AUTO") or "1").strip().lower() in (
                "0", "false", "off", "no"):
            return {"skipped": "QD_TAIL_EVAL_AUTO off"}
        try:
            from app.utils.trading_calendar import is_trading_day_today
            if not is_trading_day_today():
                return {"skipped": f"{date.today().isoformat()} not a trading day"}
        except Exception as exc:  # noqa: BLE001 —— 日历不可用降级为不检查
            logger.warning("[tail_eval] 交易日检查失败(降级): %s: %s",
                           type(exc).__name__, exc)
        res = pipeline()
        logger.info("[tail_eval] daily done: %s", {k: res[k] for k in ("evaluate", "record")})
        return res
    except Exception as exc:  # noqa: BLE001
        logger.warning("[tail_eval] run_daily 失败(已隔离): %s: %s", type(exc).__name__, exc)
        return {"error": f"{type(exc).__name__}: {exc}"}


if __name__ == "__main__":  # 手工补跑：python -m app.agent.domain_packs.finance.tail_eval
    print(datetime.now().isoformat(timespec="seconds"), pipeline())
