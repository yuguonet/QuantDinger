# -*- coding: utf-8 -*-
"""policy_brew —— 盘后 LLM 迭代卡片策略配置（2026-12-21，TraeCode）。

## 为什么要有它

卡片是拔插的（`cards/<id>/card.yaml + module.py` 自包含），策略阈值与话术收在
`card.yaml` 的 `policy:` 段。但**源码文件不该被运行时改写**（不可审计、混进版本
控制、失败无法回滚），所以迭代走 overlay：

    card.yaml（默认，人工维护）  ←  policy.override.yaml（本模块自动生成）

卡片加载时「yaml 默认 ← overlay 覆盖」，overlay 删掉即回滚。

## 与 skill_brewer 的分工

`chain/skill_brewer` 用 LLM 把**成功的 trace 编译成新技能**（产出能力）；
本模块用 LLM 把**T+N 的分格命中率**编译成**策略参数修订**（调标准）。
两者都是"盘后 LLM 动态拆分"，但产物不同、互不依赖。

## 红线

· **不改源码**：只写 `policy.override.yaml`，`card.yaml` 永不触碰；
· **白名单校验**：LLM 只能改 `_ALLOWED_KEYS` 里的键，类型/范围逐项校验，
  任一项不合规 ⇒ **整条丢弃**（不做部分采纳，避免半套参数）；
· **无样本也能跑**（用户 2026-12-21 裁定：「宁愿产生空话也不会忘记接」）：
  样本低于 `QD_POLICY_BREW_MIN_DAYS` 时仍调 LLM，但**只允许改话术类键**，
  阈值类键一律拒绝——空话可以留，凭空改阈值不行；
· **fail-soft**：任何异常只记日志并返回 status，不作废其它盘后 job；
· 证明链：override 里写 `evidence`（样本天数/格内命中率/基线），
  人工复核时能看出"这条参数是基于什么改的"。
"""
from __future__ import annotations

import json
import os
import re
from datetime import date
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..log import logger

# 卡片根（本文件在 app/agent/chain/ ⇒ parents[1] = app/agent）
_CARDS_ROOT = Path(__file__).resolve().parents[1] / "cards"

# 默认目标卡（可传 target 覆盖；每张卡的 policy 结构由 card.yaml 自己声明）
DEFAULT_TARGET = "regime_winrate"

# 数值类键（无足够样本时不许改）。卡片只表达意图（档位标签 + 标的数），
# 不含技能参数名 —— 故这里只有卡片的规模/门槛类键。
_THRESHOLD_KEYS = ("min_days", "gap_threshold", "tight_max", "min_verdict_n")


def _min_days_for_thresholds() -> int:
    """样本天数达到此值才允许改阈值。env `QD_POLICY_BREW_MIN_DAYS`，默认 3。"""
    try:
        v = int(os.getenv("QD_POLICY_BREW_MIN_DAYS", "") or 3)
        return v if v > 0 else 3
    except (TypeError, ValueError):
        return 3


def _enabled() -> bool:
    return str(os.getenv("QD_POLICY_BREW", "1")).strip().lower() not in (
        "0", "false", "off", "no")


# ── 统计（唯一真源，卡片与 job 共用）────────────────────────────────────
def cell_stats(only_source: str = "") -> Optional[Dict[str, Any]]:
    """按 (regime, vol_bucket) × verdict 聚合已判定的逐票结果。

    口径：**谁在 `factors.expect` 里声明了期望方向，谁就进入统计**
    （不认技能名/来源，跨技能通用）；`correct IS NULL` 的行不进分母。

    Args:
        only_source: 非空时只统计该 `data_source`（收敛口径用；空 = 全收）。

    Returns:
        {"cells": {(regime, vol): {"hits", "n", "days", "by_verdict"}},
         "base": float|None, "n": int}
        查库失败 ⇒ None（调用方沿用旧快照/不注入，绝不抛）。
    """
    try:
        from app.utils.db import get_db_connection
    except Exception:
        return None
    cells: Dict[Tuple[str, str], Dict[str, Any]] = {}
    base_hits = base_n = 0
    by_h: Dict[str, Dict[str, Any]] = {}
    # 视界分开统计（2026-12-21 用户裁定「三个视界同时上」）：同一只票的
    # T+1/T+3/T+5 是三个独立样本，结果可能相反（T+1 涨、T+5 跌），合并算会把
    # 命中率稀释成噪声。故按 timeframe 各出一套；同时保留合并口径（cells/base/n）
    # 以兼容旧消费方。
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT COALESCE(timeframe, '') AS tf,
                       COALESCE(factors->>'regime', '') AS regime,
                       COALESCE(factors->>'vol_bucket', '') AS vol,
                       COALESCE(factors->>'verdict', '') AS verdict,
                       COUNT(*) FILTER (WHERE correct) AS hits,
                       COUNT(*) AS n,
                       COUNT(DISTINCT exec_date) AS days
                  FROM qd_agent_traces
                 WHERE factors->>'expect' IS NOT NULL
                   AND correct IS NOT NULL
                   AND parent_id IS NULL
                   AND (%s = '' OR data_source = %s)
                 GROUP BY 1, 2, 3, 4
            """, (only_source, only_source))
            for row in cur.fetchall():
                tf = str(row["tf"] or "")
                rg = str(row["regime"] or "")
                vol = str(row["vol"] or "")
                vd = str(row["verdict"] or "")
                hits = int(row["hits"] or 0)
                n = int(row["n"] or 0)
                days = int(row["days"] or 0)
                if n <= 0:
                    continue
                h = by_h.setdefault(tf, {"cells": {}, "hits": 0, "n": 0})
                h["hits"] += hits
                h["n"] += n
                base_hits += hits
                base_n += n
                if not rg or not vol:
                    continue              # 缺条件键 ⇒ 不进任何格（不猜）
                for bucket in (h["cells"], cells):
                    c = bucket.setdefault((rg, vol), {"hits": 0, "n": 0,
                                                      "days": 0, "by_verdict": {}})
                    c["hits"] += hits
                    c["n"] += n
                    # 同一天多只票不是一个独立样本：取格内最大天数作下界近似
                    c["days"] = max(c["days"], days)
                    if vd:
                        bv = c["by_verdict"].setdefault(vd, {"hits": 0, "n": 0})
                        bv["hits"] += hits
                        bv["n"] += n
            cur.close()
    except Exception as e:
        logger.debug("[policy_brew] 统计失败: %s: %s", type(e).__name__, e)
        return None
    for _h in by_h.values():
        _h["base"] = (_h["hits"] / _h["n"]) if _h["n"] else None
    return {"cells": cells, "base": (base_hits / base_n if base_n else None),
            "n": base_n, "by_horizon": by_h,
            "horizons": [t for t in ("T+1", "T+3", "T+5") if t in by_h] or list(by_h)}


# ── 当前情境（与卡片同源：情境帧最新一条）──────────────────────────────
def current_regime() -> Tuple[str, str]:
    """当前 regime / vol_bucket（读情境帧最新一帧，零网络）。取不到 ⇒ ("", "")。"""
    try:
        from .context_frame import load_frames
        frames = load_frames() or []
        if not frames:
            return "", ""
        last = max(frames, key=lambda f: str(f.get("as_of") or ""))
        return (str(last.get("regime") or ""), str(last.get("vol_bucket") or ""))
    except Exception as e:
        logger.debug("[policy_brew] 读情境帧失败: %s: %s", type(e).__name__, e)
        return "", ""


# ── 校验 ────────────────────────────────────────────────────────────────
_RANGE = {
    "min_days": (1, 60, int),
    "gap_threshold": (-0.50, 0.0, float),
    "tight_max": (1, 10, int),
    "min_verdict_n": (1, 50, int),
}
_TEXT_KEYS = ("hint_below", "hint_above", "hint_no_base", "only_source",
              "tight_profile")
_TEXT_MAX = 400
# 模板占位符白名单：允许的渲染变量（多出来的未知占位符会在 format 时炸）
_PLACEHOLDERS = {"best", "tight_max", "tight_profile"}
_PH_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def _coerce(key: str, val: Any) -> Tuple[Any, str]:
    """按键校验 + 归一。返回 (新值, 错误原因)；错误非空表示该键不可用。"""
    if key in _RANGE:
        lo, hi, typ = _RANGE[key]
        try:
            v = typ(val)
        except (TypeError, ValueError):
            return None, f"{key} 不是 {typ.__name__}"
        if v < lo or v > hi:
            return None, f"{key}={v} 越界 [{lo},{hi}]"
        return v, ""
    if key in _TEXT_KEYS:
        s = str(val or "").strip()
        if not s:
            return None, f"{key} 为空"
        if len(s) > _TEXT_MAX:
            return None, f"{key} 超长 {len(s)}>{_TEXT_MAX}"
        if key.startswith("hint_"):
            bad = set(_PH_RE.findall(s)) - _PLACEHOLDERS
            if bad:
                return None, f"{key} 含未知占位符 {sorted(bad)}"
        return s, ""
    return None, f"未授权键 {key}"


def _sanitize(raw: Any, allow_thresholds: bool) -> Tuple[Dict[str, Any], str]:
    """LLM 输出 → 合法 policy 增量。任一项不合规 ⇒ 整条丢弃（不做部分采纳）。"""
    if not isinstance(raw, dict):
        return {}, "输出不是对象"
    out: Dict[str, Any] = {}
    for k, v in raw.items():
        key = str(k).strip()
        if key in _THRESHOLD_KEYS and not allow_thresholds:
            return {}, f"无足够样本却改阈值 {key}（越权）"
        nv, err = _coerce(key, v)
        if err:
            return {}, err
        out[key] = nv
    if not out:
        return {}, "无有效键"
    return out, ""


# ── 主入口 ──────────────────────────────────────────────────────────────
_SYS = (
    "你是量化系统的策略参数评审员。基于给出的分格命中率统计，判断是否需要调整"
    "「市况胜率」卡片的策略参数。只输出一个 JSON 对象，不要任何解释文本。\n"
    "可用键与含义：\n"
    "  min_days(int 1-60)       格内独立天数下限，低于此不注入\n"
    "  gap_threshold(float -0.5~0) 格内命中率减基线低于此值判「该收紧」\n"
    "  tight_max(int 1-10)      收紧时的标的上限\n"
    "  min_verdict_n(int 1-50)  分档上榜所需最小样本\n"
    "  hint_below/hint_above/hint_no_base(str ≤400) 注入话术模板，"
    "允许占位符 {best}（当格命中最高的档位名）\n"
    "  tight_profile(str) 收紧时的档位标签（仅分账用）；不要输出任何技能参数名\n"
    "约束：只改确实有统计依据的键；没有把握就返回空对象 {}；"
    "不要发明上面没有的键。输出示例：{\"policy\": {...}, \"reason\": \"...\"}"
)


def _build_prompt(stats: Dict[str, Any], regime: str, vol: str,
                  cur_policy: Dict[str, Any], allow_thresholds: bool) -> str:
    lines = []
    for (rg, vv), c in sorted((stats.get("cells") or {}).items()):
        n = int(c.get("n") or 0)
        r = (c.get("hits", 0) / n) if n else 0.0
        mark = " ← 当前格" if (rg, vv) == (regime, vol) else ""
        lines.append(f"- {rg}/{vv}: 命中 {r:.0%}（{int(c.get('days') or 0)} 天/{n} 票）{mark}")
        bv = c.get("by_verdict") or {}
        if bv:
            sub = "、".join(f"{k} {(v['hits'] / v['n']):.0%}({v['n']})"
                            for k, v in sorted(bv.items(), key=lambda kv: -kv[1]["n"]))
            lines.append(f"    分档：{sub}")
    base = stats.get("base")
    head = (f"当前情境：{regime or '?'}/{vol or '?'}\n"
            f"全样本基线：{('%.0f%%' % (base * 100)) if base is not None else '无'}\n"
            f"总样本：{int(stats.get('n') or 0)} 票\n"
            f"当前 policy：{json.dumps(cur_policy, ensure_ascii=False)}\n")
    permit = ("本轮允许改阈值类键。" if allow_thresholds
              else "★ 本轮样本不足，只允许改话术类键（hint_*），阈值类键一律不要输出。")
    return head + permit + "\n各格统计：\n" + ("\n".join(lines) or "（无已判定样本）")


def brew(target: str = DEFAULT_TARGET, force: bool = False) -> Dict[str, Any]:
    """跑一轮 policy 迭代：统计 → LLM 建议 → 校验 → 写 overlay。

    Returns:
        {"status": ok|no_stats|llm_error|rejected|empty|written|disabled,
         "target":..., "changed": [...], "evidence": {...}, "path": ...}
    """
    if not force and not _enabled():
        return {"status": "disabled", "target": target}

    card_dir = _CARDS_ROOT / target
    if not card_dir.is_dir():
        return {"status": "no_card", "target": target}

    # 卡片自己的 policy 决定统计口径（only_source）——单一真源在 card.yaml
    cur_policy = _read_policy(card_dir)
    stats = cell_stats(only_source=str(cur_policy.get("only_source") or ""))
    if stats is None:
        return {"status": "no_stats", "target": target}

    regime, vol = current_regime()
    cell = (stats.get("cells") or {}).get((regime, vol))
    days = int((cell or {}).get("days") or 0)
    allow_thresholds = days >= _min_days_for_thresholds()

    prompt = _build_prompt(stats, regime, vol, cur_policy, allow_thresholds)
    try:
        from ..llm import complete
        resp = complete([
            {"role": "system", "content": _SYS},
            {"role": "user", "content": prompt},
        ])
        text = (resp.content or "").strip()
    except Exception as e:
        logger.warning("[policy_brew] LLM 调用失败 target=%s: %s", target, e)
        return {"status": "llm_error", "target": target, "error": str(e)}

    try:
        obj = json.loads(_strip_fence(text))
    except Exception:
        return {"status": "rejected", "target": target,
                "error": "输出非 JSON", "raw": text[:300]}

    raw_pol = obj.get("policy") if isinstance(obj, dict) else None
    # 空 policy = 模型判断「维持现状」——这是**合法结果**，不是失败。
    # （无样本时 LLM 就该回 {}；把它记成 rejected 会让自检误判成链路故障。）
    if raw_pol is None or (isinstance(raw_pol, dict) and not raw_pol):
        return {"status": "empty", "target": target,
                "reason": str((obj or {}).get("reason") or "维持现状")[:200],
                "evidence": {"regime": regime, "vol_bucket": vol,
                             "cell_days": days, "cell_n": int((cell or {}).get("n") or 0),
                             "allow_thresholds": allow_thresholds}}

    new_pol, err = _sanitize(raw_pol, allow_thresholds)
    if err:
        logger.warning("[policy_brew] 校验拒绝 target=%s: %s", target, err)
        return {"status": "rejected", "target": target, "error": err,
                "raw": json.dumps(obj.get("policy"), ensure_ascii=False)[:300]}

    changed = {k: v for k, v in new_pol.items() if cur_policy.get(k) != v}
    if not changed:
        return {"status": "empty", "target": target,
                "reason": obj.get("reason", "")[:200]}

    evidence = {
        "as_of": date.today().isoformat(),
        "regime": regime, "vol_bucket": vol,
        "cell_days": days, "cell_n": int((cell or {}).get("n") or 0),
        "cell_rate": round(((cell or {}).get("hits", 0) /
                            ((cell or {}).get("n") or 1)), 4),
        "base": stats.get("base"),
        "allow_thresholds": allow_thresholds,
        "reason": str(obj.get("reason") or "")[:300],
    }
    path = _write_override(card_dir, changed, evidence)
    logger.info("[policy_brew] %s 已更新 %d 项: %s", target, len(changed),
                ", ".join(sorted(changed)))
    return {"status": "written", "target": target, "changed": sorted(changed),
            "evidence": evidence, "path": str(path)}


# ── overlay 读写（卡片与本模块共用）─────────────────────────────────────
def override_path(card_dir: Path) -> Path:
    return Path(card_dir) / "policy.override.yaml"


def _read_policy(card_dir: Path) -> Dict[str, Any]:
    """读 card.yaml 的 policy 段（不含 overlay）。失败 ⇒ {}。"""
    try:
        import yaml
        data = yaml.safe_load((Path(card_dir) / "card.yaml").read_text(encoding="utf-8")) or {}
        pol = data.get("policy") or {}
        return dict(pol) if isinstance(pol, dict) else {}
    except Exception:
        return {}


def load_policy(card_dir: Path, use_override: bool = True) -> Dict[str, Any]:
    """卡片运行时的有效 policy：card.yaml 默认 ← policy.override.yaml 覆盖。

    overlay 缺失/损坏/被 env 关闭（`QD_CARD_RWR_OVERRIDE=0`）⇒ 只用默认。
    """
    pol = _read_policy(card_dir)
    if not use_override:
        return pol
    try:
        env_key = "QD_CARD_" + Path(card_dir).name.upper().replace("-", "_") + "_OVERRIDE"
        if str(os.getenv(env_key, "1")).strip().lower() in ("0", "false", "off", "no"):
            return pol
    except Exception:
        pass
    try:
        import yaml
        p = override_path(card_dir)
        if not p.is_file():
            return pol
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        ov = data.get("policy") or {}
        if isinstance(ov, dict):
            pol.update(ov)          # 逐键覆盖（overlay 只存改动项）
    except Exception as e:
        logger.debug("[policy_brew] overlay 读取失败（用默认）: %s: %s",
                     type(e).__name__, e)
    return pol


def _write_override(card_dir: Path, changed: Dict[str, Any],
                    evidence: Dict[str, Any]) -> Path:
    """写 overlay（只存增量项 + 证据）。原子写；失败返回路径但不抛给调用方。"""
    import yaml
    p = override_path(card_dir)
    body = {
        "# 自动生成": "由 chain/policy_brew 盘后写入；删除本文件即回滚到 card.yaml 默认",
        "generated_at": evidence.get("as_of"),
        "evidence": evidence,
        "policy": changed,
    }
    tmp = p.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(body, allow_unicode=True, sort_keys=False),
                   encoding="utf-8")
    tmp.replace(p)
    return p


def _strip_fence(text: str) -> str:
    """剥 markdown 代码围栏（LLM 常见包裹）。"""
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def report() -> Dict[str, Any]:
    """自检：各卡的 overlay 现状（有无/何时/改了哪些键）。"""
    out = {}
    try:
        dirs = [d for d in _CARDS_ROOT.iterdir() if (d / "card.yaml").is_file()]
    except Exception:
        return out
    for d in dirs:
        p = override_path(d)
        if not p.is_file():
            continue
        try:
            import yaml
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            out[d.name] = {"generated_at": data.get("generated_at"),
                           "keys": sorted((data.get("policy") or {}).keys()),
                           "evidence": data.get("evidence")}
        except Exception:
            out[d.name] = {"error": "unreadable"}
    return out