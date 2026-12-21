# -*- coding: utf-8 -*-
"""regime_winrate：pre_plan 注入「当前市况格子的历史命中率」。

## 它补的是哪一段断链（2026-12-21，TraeCode）

链路里「市况 → 命中率」的原料全部存在，但从来没汇合到决策口：

    regime/vol_bucket   chain/context_frame（每日盘后落帧）
    逐票 T+N 判定       qd_agent_traces（data_source='market-screener'）
    条件分格             chain/evidence.condition_key（regime|vol_bucket）
    ↑ 以上都在跑
    ✗ 但没有一处把「当前这一格的胜率」在 pre_plan 时刻告诉模型

此前唯一的注入是 `qd_agent.py` 的「校准参考」（`domain_calib` 层，键是**域**），
且注释明写「校准质量非胜率」——它修的是置信度尺度，不改选择。`weight_hints`
注入的也是域级命中率（finance 55%），对「今天该不该出手」零区分力。

## 本卡的口径

· 分格键 = (regime, vol_bucket)，与 `chain/evidence` 同源；
· 对错 = `qd_agent_traces.correct`（由 evaluator 按 `factors.expect` 判定，
  见 `market-screener/scripts/run.py::_EXPECT_BY_VERDICT`）；
· 样本量按**独立天数**计（同一天几十只票不是一个独立样本，此口径与
  `chain/calib_feed` 的「折算簇数」同哲学：同批次票只算一天）。
· 低于 `QD_CARD_RWR_MIN_DAYS` 天 ⇒ **不注入**（只记 metric）。
  理由：样本不足时给一个数字，模型会当依据用；沉默才是正确的行为。

## 红线

· 只读：不写库、不改 trace、不触发任何 LLM；
· fail-open：查库/读帧失败 ⇒ 本轮不注入，行为与没有本卡完全一致；
· 进程内 TTL 缓存（默认 600s）：pre_plan 在每条消息的热路径上，盘后一天一变。
· 领域词只出现在 `domains: [finance]` 与卡片自身文案里；evaluator / 统计层
  不认任何技能名（跨域复用不受影响）。

## 拔插点（2026-12-21，TraeCode）

代码只做「读数据 → 算比率 → 套模板」，**不含任何档位名、不放策略数值**：

· 档位名（机会区/观察区/深亏高发区…）来自数据（`factors.verdict`），
  模板里的 `{best}` 由当格命中率算出 —— 换技能/换判据档位，本文件零改动；
· 阈值与话术全部在 `card.yaml` 的 `policy:` 段（env 可覆盖 min_days/TTL）；
· 因此**盘后 LLM（`chain/skill_brewer` 同族范式）只需改写 policy 配置**，
  就能让本卡的判断标准随复盘结果演化，不必改代码 —— 这也是它与
  `cards/anti_pattern`（YAML 声明 + 引擎通用执行）保持一致的原因。
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ...log import logger
from ..runtime import Effect

# 进程内快照（pre_plan 热路径；盘后一天一变）
_LOCK = threading.Lock()
_SNAP: Dict[str, Any] = {"ts": 0.0, "cells": {}, "base": None, "n": 0, "days": 0}
_DEFAULT_TTL = 600.0

# 拔插配置（策略话术/阈值）来自同目录 card.yaml 的 `policy:` 段。
# 缺文件/缺字段 ⇒ 用下面这份极简默认（不给具体档位名，保持跨技能通用）。
_POLICY_DEFAULT: Dict[str, Any] = {
    "min_days": 5, "gap_threshold": -0.05, "tight_max": 3, "min_verdict_n": 3,
    "hint_below": "⇒ 低于基线：本轮收紧，标的数压到 {tight_max} 以内。",
    "hint_above": "⇒ 不低于基线：可正常执行。",
    "hint_no_base": "⇒ 无全样本基线可比，仅作参考。",
}


def _policy() -> Dict[str, Any]:
    """有效策略配置：`card.yaml` 默认 ← `policy.override.yaml` 覆盖（盘后 LLM 写入）。

    读写口径与写入方 `chain/policy_brew` 同源（单一真源），卡片不自己拼 yaml 路径。
    不缓存：两个小文件、pre_plan 每轮一次；缓存会让盘后改的配置在本进程内不生效。
    """
    pol = dict(_POLICY_DEFAULT)
    try:
        from pathlib import Path
        from ...chain.policy_brew import load_policy
        pol.update(load_policy(Path(__file__).resolve().parent))
    except Exception as e:
        logger.debug("[regime_winrate] policy 读取失败（用默认）: %s: %s",
                     type(e).__name__, e)
    return pol


def _ttl() -> float:
    try:
        v = float(os.getenv("QD_CARD_RWR_TTL", "") or _DEFAULT_TTL)
        return v if v > 0 else _DEFAULT_TTL
    except (TypeError, ValueError):
        return _DEFAULT_TTL


def _min_days() -> int:
    """格内最少独立天数（低于此不注入）。优先级：env > card.yaml > 内置默认。"""
    try:
        v = int(os.getenv("QD_CARD_RWR_MIN_DAYS", "") or 0)
        if v > 0:
            return v
    except (TypeError, ValueError):
        pass
    try:
        v = int(_policy().get("min_days") or 0)
        return v if v > 0 else 5
    except (TypeError, ValueError):
        return 5


def _load_stats() -> Optional[Dict[str, Any]]:
    """取分格统计 —— 复用 `chain/policy_brew.cell_stats`（唯一真源）。

    卡片与盘后 job 必须用**同一个**统计口径，否则"注入的依据"和"迭代的依据"
    会分叉（各算一份是这类系统最常见的漂移源）。口径与口径说明见该函数 docstring。

    ★ 不按技能名/来源过滤：谁声明了 `factors.expect` 谁就进入统计；
      `policy.only_source` 仅在需要收敛时填（默认空 = 全收）。
    """
    try:
        from ...chain.policy_brew import cell_stats
        pol = _policy()
        return cell_stats(only_source=str(pol.get("only_source") or "").strip())
    except Exception as e:
        logger.debug("[regime_winrate] 统计失败（不注入）: %s: %s",
                     type(e).__name__, e)
        return None


def _snapshot() -> Dict[str, Any]:
    """带 TTL 的快照（fail-open：回源失败沿用上次成功的值）。"""
    now = time.time()
    if _SNAP["ts"] and (now - _SNAP["ts"]) < _ttl():
        return _SNAP
    with _LOCK:
        if _SNAP["ts"] and (now - _SNAP["ts"]) < _ttl():
            return _SNAP
        got = _load_stats()
        if got is None:
            return _SNAP          # 沿用旧值（首轮失败 = 空，等于不注入）
        _SNAP.update(got)
        _SNAP["ts"] = now
        return _SNAP


def _current_regime() -> Tuple[str, str]:
    """当前 regime / vol_bucket —— 复用 `chain/policy_brew.current_regime`（同源）。

    帧缺失/字段为空 ⇒ ("", "")，卡片不注入（不猜市况）。
    """
    try:
        from ...chain.policy_brew import current_regime
        return current_regime()
    except Exception as e:
        logger.debug("[regime_winrate] 读情境帧失败: %s: %s", type(e).__name__, e)
        return "", ""


def _fmt_cell(regime: str, vol: str,
              items: List[Tuple[str, Dict[str, Any], Optional[float]]]
              ) -> Tuple[str, Optional[float], int]:
    """多视界摘要 → (文本, 综合 gap, 达标票数合计)。

    ★ 三个视界并列展示（2026-12-21 用户裁定「三个视界同时上」）：同一只票的
      T+1/T+3/T+5 是独立样本，结果常相反，必须分开看、各自给命中率。
    ★ 判定用**加权平均 gap**（权重在 card.yaml `horizon_weights`，默认
      T+1 .5 / T+3 .3 / T+5 .2）：样本不足的视界不参与。
    ★ 不写死任何档位名：`{best}` 从当格数据算出 —— 拔插点全在 card.yaml。
    """
    pol = _policy()
    try:
        min_vn = int(pol.get("min_verdict_n") or 3)
    except (TypeError, ValueError):
        min_vn = 3
    try:
        gap_th = float(pol.get("gap_threshold") or -0.05)
    except (TypeError, ValueError):
        gap_th = -0.05
    try:
        weights = dict(pol.get("horizon_weights") or {})
    except (TypeError, ValueError):
        weights = {}
    default_w = {"T+1": 0.5, "T+3": 0.3, "T+5": 0.2}

    lines = [f"【市况胜率】当前 {regime}/{vol}（分视界）"]
    wsum = wgap = 0.0
    ok_n = 0
    for tf, cell, base in items:
        n, days = int(cell.get("n") or 0), int(cell.get("days") or 0)
        rate = (cell.get("hits", 0) / n) if n else 0.0
        seg = f"  {tf} 命中 {rate:.0%}（{days} 天/{n} 票）"
        if days < _min_days():
            lines.append(seg + "｜样本不足")
            continue
        ok_n += n
        if base is not None:
            seg += f"｜基线 {base:.0%}（{rate - base:+.0%}）"
        lines.append(seg)
        if base is not None:
            try:
                ww = float(weights.get(tf, default_w.get(tf, 0.0)) or 0.0)
            except (TypeError, ValueError):
                ww = default_w.get(tf, 0.0)
            wsum += ww
            wgap += ww * (rate - base)
        # 分档只取 T+1（其余视界同源，重复展示无信息增量）
        if tf == "T+1":
            bv = cell.get("by_verdict") or {}
            rows = []
            for vd, st in sorted(bv.items(), key=lambda kv: -(kv[1].get("n") or 0)):
                sn = int(st.get("n") or 0)
                if sn < min_vn:
                    continue
                rows.append(f"{vd} {st['hits'] / sn:.0%}({sn})")
            if rows:
                lines.append("  分档：" + " / ".join(rows[:4]))

    gap = (wgap / wsum) if wsum else None
    if gap is None:
        lines.append(str(pol.get("hint_no_base") or "").strip())
    elif gap < gap_th:
        # 卡片只表达意图：档位标签 + 标的数上限，**不含任何技能参数名**。
        # JSON 由代码拼（非模板占位符）：保证一定合法，模型可原样照抄。
        try:
            import json
            call = {"profile": str(pol.get("tight_profile") or "strict"),
                    "kwargs": {"max_candidates": int(pol.get("tight_max") or 3)}}
            lines.append(str(pol.get("hint_below") or "").strip())
            lines.append(json.dumps(call, ensure_ascii=False))
        except Exception:
            lines.append(str(pol.get("hint_below") or "").strip())
    else:
        lines.append(str(pol.get("hint_above") or "").strip())
    return "\n".join(lines), gap, ok_n


def _on_pre_plan(ctx: dict) -> List[Effect]:
    regime, vol = _current_regime()
    if not regime or not vol:
        # 情境不可用（帧缺失/字段空）⇒ 沉默，不推测市况
        return [Effect("metric", {"metric": "regime_winrate_injected", "value": 0.0,
                                  "window": "run", "card_id": "regime_winrate",
                                  "card_version": 1, "reason": "no_frame"})]
    snap = _snapshot()
    by_h = snap.get("by_horizon") or {}
    # 三个视界各自取格（分开统计，不合并）
    items: List[Tuple[str, Dict[str, Any], Optional[float]]] = []
    for tf in ("T+1", "T+3", "T+5"):
        h = by_h.get(tf) or {}
        cell = (h.get("cells") or {}).get((regime, vol))
        if cell:
            items.append((tf, cell, h.get("base")))
    if not items:
        return [Effect("metric", {"metric": "regime_winrate_injected", "value": 0.0,
                                  "window": "run", "card_id": "regime_winrate",
                                  "card_version": 1, "reason": "no_cell",
                                  "regime": regime, "vol": vol})]
    # 至少要有一个视界样本达标才注入（全不达标 ⇒ 给数字会被当依据用）
    ok = [x for x in items if int(x[1].get("days") or 0) >= _min_days()]
    if not ok:
        return [Effect("metric", {"metric": "regime_winrate_injected", "value": 0.0,
                                  "window": "run", "card_id": "regime_winrate",
                                  "card_version": 1, "reason": "insufficient",
                                  "days": max(int(x[1].get("days") or 0)
                                              for x in items)})]
    text, gap, n_ok = _fmt_cell(regime, vol, items)
    return [
        Effect("inject_context", text),
        Effect("metric", {"metric": "regime_winrate_injected", "value": 1.0,
                          "window": "run", "card_id": "regime_winrate",
                          "card_version": 1, "regime": regime, "vol": vol,
                          "horizons": [x[0] for x in ok]}),
        Effect("metric", {"metric": "regime_winrate_cell_n", "value": float(n_ok),
                          "window": "run", "card_id": "regime_winrate",
                          "card_version": 1}),
        # 综合 gap（加权平均；无基线时为 0 而非 None，metric 只吃数值）
        Effect("metric", {"metric": "regime_winrate_gap",
                          "value": round(gap or 0.0, 4),
                          "window": "run", "card_id": "regime_winrate",
                          "card_version": 1}),
    ]


def register(rt, card) -> None:
    rt.register(card, "pre_plan", _on_pre_plan, priority=35)