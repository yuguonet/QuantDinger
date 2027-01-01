# -*- coding: utf-8 -*-
"""卡片裁判 —— 通用、拔插，不认识任何卡片名。

## 解决什么问题

此前 `Effect("metric")` 只写 trace 与 `data/metrics/card_metrics.jsonl`，**没有任何消费方**
⇒ 除 `regime_winrate`（自带 policy_brew 闭环）外，其余卡的 `kill_criteria` /
`review_anchor` 都只写给人看，从来不会自动执行。本模块就是那个缺失的消费方。

## 判据（数据说话，不做文本解析）

对每张「有行为」的卡，比较**有注入**与**无注入**样本的 correct 率：

    有注入 - 无注入 < -margin  且 两侧样本都够  ⇒ 建议降级（自动）
    ≥ 0                                        ⇒ 保持
    介于两者之间                                ⇒ 观察

原料全部来自 `qd_agent_traces` 根节点：`factors->'cards_injected'` + `correct`
（前者由 `trace_collector` 落库，后者由 EvalWorker T+N 回填）。

## 拔插

· 卡片清单来自 `cards/*/card.yaml`（glob）——加卡删卡自动生效，无硬编码名单；
· `kind: asset` 或 `hooks: []` 的卡不参与效果对比（它们没有行为，判据是"有无消费方"）；
· 自动降级只写 `cards/<id>/judge.override.json`（**不动源码**，删掉即回滚），
  由 `cards/registry` 装载时读取；
· **只降不升**：升 active 需要人确认，避免裁判自己把噪声当收益。

## 红线

· 阈值走 env（`QD_CARD_JUDGE_MIN_N` / `QD_CARD_JUDGE_MARGIN` / `QD_CARD_JUDGE_AUTO`）；
· 样本不足一律 `insufficient`，**不给倾向性结论**（没样本时的建议只会误导）；
· 全程 fail-soft：读库/写文件失败只回错误，不影响盘后其他任务。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import yaml
except ImportError:                                    # pragma: no cover
    yaml = None

from ..log import logger

_CARDS_DIR = Path(__file__).resolve().parent.parent / "cards"
_OVERRIDE_NAME = "judge.override.json"


def _num(name: str, default, bit: Optional[float] = None) -> float:
    raw = os.getenv(name, "")
    try:
        v = float(raw) if raw not in ("", None) else float(default)
    except (TypeError, ValueError):
        v = float(default)
    return v if bit is None or v >= bit else float(default)


def _load_cards() -> List[Tuple[str, dict, Path]]:
    """扫 card.yaml（拔插：新增/删除卡片自动反映，无需改本文件）。"""
    out: List[Tuple[str, dict, Path]] = []
    if yaml is None:
        return out
    for p in sorted(_CARDS_DIR.glob("*/card.yaml")):
        try:
            d = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        cid = str(d.get("id") or "").strip()
        if cid and cid == p.parent.name and d.get("status"):
            out.append((cid, d, p.parent))
    return out


def _samples(days: int) -> Dict[str, List[Tuple[set, bool]]]:
    """{timeframe: [(本轮注入的卡集合, correct)]} —— 三个视界分开（不混算）。

    同一只票的 T+1/T+3/T+5 是独立样本且结果常相反；混算会把正确率稀释成噪声，
    故按视界各自成组，由 `judge` 分别评估后加权。
    """
    try:
        from app.utils.db import get_db_connection
    except Exception as e:
        logger.warning("[card_judge] db import 失败: %s: %s", type(e).__name__, e)
        return {}
    out: Dict[str, List[Tuple[set, bool]]] = {}
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT COALESCE(timeframe, '') AS tf,
                       factors->'cards_injected' AS ci, correct
                  FROM qd_agent_traces
                 WHERE parent_id IS NULL
                   AND correct IS NOT NULL
                   AND exec_date >= (CURRENT_DATE - %s::int)
            """, (int(days),))
            for r in cur.fetchall():
                tf = (r.get("tf") if isinstance(r, dict) else r[0]) or ""
                ci = r.get("ci") if isinstance(r, dict) else r[1]
                ok = r.get("correct") if isinstance(r, dict) else r[2]
                if isinstance(ci, str):
                    try:
                        ci = json.loads(ci)
                    except Exception:
                        ci = []
                out.setdefault(str(tf), []).append((set(map(str, ci or [])),
                                                    bool(ok)))
    except Exception as e:
        logger.warning("[card_judge] 读样本失败: %s: %s", type(e).__name__, e)
        return {}
    return out


def _horizon_weights() -> Dict[str, float]:
    """视界权重（`QD_CARD_HORIZON_WEIGHTS` 可覆盖，默认 1:3:5 = .5/.3/.2）。"""
    d = {"T+1": 0.5, "T+3": 0.3, "T+5": 0.2}
    raw = os.getenv("QD_CARD_HORIZON_WEIGHTS", "")
    if raw:
        try:
            got = json.loads(raw)
            if isinstance(got, dict):
                for k, v in got.items():
                    d[str(k)] = float(v)
        except (ValueError, TypeError):
            pass
    return d


def _write_override(cdir: Path, cid: str, gap: float) -> None:
    """自动降级：写卡片目录下的 override（registry 装载时读取，删文件即回滚）。"""
    payload = {
        "status": "shadow",
        "reason": f"三视界加权 gap={gap:+.2f}（有注入更差）",
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        # 到期自动失效：避免一次噪声样本把卡片永久按住
        "expires": time.strftime("%Y-%m-%d", time.localtime(time.time() + 30 * 86400)),
        "by": "card_judge",
    }
    try:
        (cdir / _OVERRIDE_NAME).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("[card_judge] 降级 %s → shadow（%s）", cid, payload["reason"])
    except OSError as e:
        logger.warning("[card_judge] 写 override 失败 %s: %s", cid, e)


def judge(days: Optional[int] = None, auto: Optional[bool] = None) -> Dict[str, Any]:
    """对全部卡片出判定；`auto` 时只自动执行降级。

    Returns:
        {"days","n_samples","base_rate","cards":[{card,verdict,n_with,...,diff}],
         "demoted": [...]}
    """
    days = int(days if days is not None else _num("QD_CARD_JUDGE_DAYS", 30, 1))
    auto = (str(os.getenv("QD_CARD_JUDGE_AUTO", "1")).lower() not in
            ("0", "false", "off")) if auto is None else bool(auto)
    min_n = int(_num("QD_CARD_JUDGE_MIN_N", 20, 1))
    margin = _num("QD_CARD_JUDGE_MARGIN", 0.05, 0.0)

    samples = _samples(days)                     # {tf: [(injected, correct)]}
    weights = _horizon_weights()
    n_by_h = {tf: len(rows) for tf, rows in samples.items()}
    n = sum(n_by_h.values())
    out: List[dict] = []
    demoted: List[str] = []

    for cid, spec, cdir in _load_cards():
        # 无行为的卡（asset / hooks 为空）不参与效果对比：它们不注入上下文，
        # 拿"有无注入"分组天然恒等于全样本，比了也没有信息。
        if str(spec.get("kind") or "") == "asset" or not (spec.get("hooks") or []):
            out.append({"card": cid, "verdict": "asset_or_idle",
                        "n_with": 0, "n_without": n})
            continue
        rec: Dict[str, Any] = {"card": cid, "status": str(spec.get("status")),
                               "by_horizon": {}}
        wsum = wgap = 0.0
        for tf, rows in sorted(samples.items()):
            w_ = [ok for ci, ok in rows if cid in ci]
            wo_ = [ok for ci, ok in rows if cid not in ci]
            if len(w_) < min_n or len(wo_) < min_n:
                # 单视界不足不影响其他视界；不足的视界不参与加权
                rec["by_horizon"][tf] = {"verdict": "insufficient",
                                         "n_with": len(w_), "n_without": len(wo_)}
                continue
            rw = sum(w_) / len(w_)
            ro = sum(wo_) / len(wo_)
            diff = rw - ro
            rec["by_horizon"][tf] = {"rate_with": round(rw, 3),
                                     "rate_without": round(ro, 3),
                                     "diff": round(diff, 3),
                                     "n_with": len(w_), "n_without": len(wo_)}
            ww = float(weights.get(tf, 0.0) or 0.0)
            wsum += ww
            wgap += ww * diff
        gap = (wgap / wsum) if wsum else None
        rec["gap"] = (round(gap, 3) if gap is not None else None)
        if gap is None:
            rec["verdict"] = "insufficient"
        elif gap < -margin:
            rec["verdict"] = "demote"
            # 只降 active（shadow 卡已经是"只观测"，再降到 disabled 需要人判断）
            if auto and str(spec.get("status")) == "active":
                _write_override(cdir, cid, gap)
                demoted.append(cid)
        elif gap >= 0:
            rec["verdict"] = "keep"
        else:
            rec["verdict"] = "watch"
        out.append(rec)

    summary = {"days": days, "n_samples": n, "n_by_horizon": n_by_h,
               "min_n": min_n, "margin": margin,
               "horizon_weights": weights, "cards": out, "demoted": demoted}
    _write_report(summary)
    return summary


def _write_report(summary: dict) -> None:
    """观测落盘：`<agent>/tmp/card_judge/latest.json`（不写卡片源码目录）。"""
    try:
        p = Path(__file__).resolve().parent.parent / "tmp" / "card_judge"
        p.mkdir(parents=True, exist_ok=True)
        (p / "latest.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as e:
        logger.debug("[card_judge] 报告写入失败: %s", e)