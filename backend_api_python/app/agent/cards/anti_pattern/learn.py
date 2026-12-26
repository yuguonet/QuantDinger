# -*- coding: utf-8 -*-
"""learn —— 失败 → 确定性护栏（W-14，2026-12-26）：把 T+N 判定失败编译成 `level=advise` 规则。

【定位】这是「教训从『记得别犯』变『再次遇到同型风险时提一句』」的**离线编译器**：
读 `qd_agent_resolutions`（锚在 T+N 真值/pnl 的判定，不是 trace 猜测）里的失败
（verdict ∈ {miss, partial}），按失败签名聚合，产出**候选 advise 规则**写入审查队列。

【三条硬边界（主报告 §9.5，防重演已删的「离线问责」）——代码内写死】
  1. **只生成 `level=advise`；`block` 必须人工升级**：`_RULE_LEVEL = "advise"` 常量，
     `compile_rules` 不提供任何改级别入口；候选也只是 `status="candidate"`（需人审），
     不会自动改运行时行为。
  2. **每条规则可追溯到 `resolution_id` + 当时 pnl/事实**：`evidence` 每条必带
     `resolution_id` / `claim_id` / `pnl`(verdict_score) / `fact`(actual+deviation)。
  3. **连续 N 周零命中 ⇒ 自动退役**：`apply_retirement` 扫 `hit_count==0` 且距
     建档/末次命中 ≥ N 周的规则，置 `status="retired"`，防规则库膨胀成噪声。

【为什么候选不自动激活（= 与人审一致）】自动生成的规则若直接改运行时行为，就是
"离线问责"复刻：错拦（即便只是提示噪声）也会污染主链。故：编译只写**审查队列**
（默认 `tmp/anti_pattern_candidates.jsonl`，`QD_LEARNED_RULES_FILE` 可覆盖），由人工
review 后再落到 `cards/anti_pattern/rules/*.yaml`（`gen_guard_rules.py` 生成冻结副本）。
候选在 N 周内既未被采纳、又零命中 ⇒ 按边界 3 自动退役（= 审查 SLA 过期）。

【纯函数优先】`compile_rules` / `apply_retirement` / `merge_rules` 都是**无 IO 纯函数**
（入参→出参），便于离线单测；读写文件只在本模块的两个 store 函数里。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

# 边界 1：唯一允许自动生成的级别（写死，compile 不提供修改入口）
_RULE_LEVEL = "advise"
_FAIL_VERDICTS = ("miss", "partial")
_EVIDENCE_MAX = 8            # 每条规则保留的证据条数上限（够追溯即可，防膨胀）
_STATUS_CANDIDATE = "candidate"
_STATUS_RETIRED = "retired"


def _now_iso(now: Optional[float] = None) -> str:
    ts = time.time() if now is None else float(now)
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s: str) -> Optional[float]:
    """ISO 秒级时间串 → epoch 秒（容错；解析失败返回 None）。"""
    s = str(s or "").strip()
    if not s:
        return None
    try:
        dt = datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def _signature_of(row: dict) -> Dict[str, str]:
    """失败签名 = (domain, claim_type, attribution)。三空 ⇒ 无签名（不可追溯，跳过）。"""
    def _clean(v: Any) -> str:
        return str(v or "").strip().lower()
    return {
        "domain": _clean(row.get("domain")),
        "claim_type": _clean(row.get("claim_type")),
        "attribution": _clean(row.get("attribution")),
    }


def _rule_id(sig: Dict[str, str]) -> str:
    """签名的稳定 id（同签名永远同 id ⇒ 可重复编译去重）。"""
    key = "|".join([sig.get("domain", ""), sig.get("claim_type", ""),
                    sig.get("attribution", "")])
    return "learned:" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def _evidence_of(row: dict) -> dict:
    """证据条目（边界 2：resolution_id + pnl + 事实快照）。"""
    return {
        "resolution_id": row.get("resolution_id"),
        "claim_id": row.get("claim_id"),
        "pnl": row.get("verdict_score"),          # 最接近 realize 的量化指标
        "fact": {"verdict": row.get("verdict"),
                 "subject": row.get("subject"),
                 "actual": row.get("actual"),
                 "deviation": row.get("deviation")},
        "resolved_at": row.get("resolved_at"),
    }


def _message_of(sig: Dict[str, str], support: int) -> str:
    """人类可读教训（框架级、零领域硬编码：只陈述"同型失败反复"，对策交人审）。"""
    parts = [f"{k}={v}" for k, v in sig.items() if v]
    sig_txt = "/".join(parts) if parts else "未分类"
    return (f"（教训·{sig_txt}）近期 {support} 次 T+N 判定失败。"
            "遇到同型判断时，先复核取证是否充分、置信度是否虚高，再下结论。")


def compile_rules(failures: List[dict], *, min_support: int = 2,
                  now: Optional[float] = None) -> List[dict]:
    """把失败判定聚合成候选 advise 规则（纯函数）。

    Args:
        failures: 判定行列表，每行至少含 verdict；理想含 domain/claim_type/
            attribution/resolution_id/claim_id/verdict_score/actual/deviation。
        min_support: 同签名最少失败次数才成规则（防单次噪声，默认 2）。
        now: 当前时间（epoch 秒，默认取系统时间；测试可注入）。

    Returns:
        候选规则列表（每条 level 恒为 "advise"、status="candidate"、带 evidence）。
    """
    min_support = max(1, int(min_support or 1))
    buckets: Dict[str, Dict[str, Any]] = {}
    for row in failures or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("verdict") or "").strip().lower() not in _FAIL_VERDICTS:
            continue
        sig = _signature_of(row)
        if not any(sig.values()):
            continue                      # 无签名 ⇒ 不可追溯，跳过（边界 2）
        rid = _rule_id(sig)
        b = buckets.get(rid)
        if b is None:
            b = buckets[rid] = {"signature": sig, "evidence": [], "_seen": set()}
        ev = _evidence_of(row)
        _ev_key = (ev.get("resolution_id"), ev.get("claim_id"))
        if _ev_key not in b["_seen"] and ev.get("resolution_id") is not None:
            b["_seen"].add(_ev_key)
            b["evidence"].append(ev)
    created = _now_iso(now)
    out: List[dict] = []
    for rid, b in buckets.items():
        support = len(b["evidence"])
        if support < min_support:
            continue
        out.append({
            "id": rid,
            # 边界 1：级别与效果写死 advise（不提供 block 自动生成路径）
            "level": _RULE_LEVEL,
            "effect": {"kind": _RULE_LEVEL},
            "status": _STATUS_CANDIDATE,     # 需人审，未激活
            "signature": dict(b["signature"]),
            "trigger": {"kind": "domain_claim_risk",
                        **{k: v for k, v in b["signature"].items() if v}},
            "message": _message_of(b["signature"], support),
            "evidence": b["evidence"][-_EVIDENCE_MAX:],
            "support": support,
            "hit_count": 0,
            "last_hit_at": None,
            "created_at": created,
            "last_seen_at": created,
        })
    out.sort(key=lambda r: (-int(r.get("support") or 0), r.get("id") or ""))
    return out


def merge_rules(existing: List[dict], fresh: List[dict],
                *, now: Optional[float] = None,
                max_rules: int = 200) -> List[dict]:
    """把新编译结果并入既有规则库（按 id 合并；保留命中/建档时间；同签名复现即重开）。

    边界 2/3 的记账在这里维护：合并后重算 `support`、刷新 `last_seen_at`；已退役的
    规则若**再次**出现同签名失败 ⇒ 重开为 candidate（问题复发，不能躺着退役）。
    """
    now = time.time() if now is None else float(now)
    by_id: Dict[str, dict] = {str(r.get("id")): dict(r) for r in (existing or [])
                              if isinstance(r, dict) and r.get("id")}
    for nr in fresh or []:
        rid = str(nr.get("id") or "")
        if not rid:
            continue
        cur = by_id.get(rid)
        if cur is None:
            by_id[rid] = dict(nr)
            continue
        # 合并证据（按 (resolution_id, claim_id) 去重，保留最近 _EVIDENCE_MAX 条）
        seen = {(e.get("resolution_id"), e.get("claim_id"))
                for e in (cur.get("evidence") or [])}
        merged = list(cur.get("evidence") or [])
        for e in (nr.get("evidence") or []):
            key = (e.get("resolution_id"), e.get("claim_id"))
            if key not in seen:
                seen.add(key)
                merged.append(e)
        cur["evidence"] = merged[-_EVIDENCE_MAX:]
        cur["support"] = max(int(cur.get("support") or 0), len(merged))
        cur["message"] = nr.get("message") or cur.get("message")
        cur["signature"] = nr.get("signature") or cur.get("signature")
        cur["trigger"] = nr.get("trigger") or cur.get("trigger")
        cur["last_seen_at"] = _now_iso(now)
        # 级别受边界 1 约束：合并后仍强制 advise
        cur["level"] = _RULE_LEVEL
        cur["effect"] = {"kind": _RULE_LEVEL}
        if cur.get("status") == _STATUS_RETIRED:
            # 同签名失败复发 ⇒ 重开候选（人审）
            cur["status"] = _STATUS_CANDIDATE
            cur.pop("retired_at", None)
        by_id[rid] = cur
    rules = list(by_id.values())
    # 容量封顶：优先淘汰已退役、support 最低、最旧的
    if len(rules) > max_rules:
        rules.sort(key=lambda r: (r.get("status") != _STATUS_RETIRED,
                                  int(r.get("support") or 0),
                                  r.get("last_seen_at") or ""))
        rules = rules[-max_rules:]
    return rules


def apply_retirement(rules: List[dict], *, weeks: int = 4,
                     now: Optional[float] = None) -> Tuple[List[dict], List[str]]:
    """边界 3：连续 N 周零命中 ⇒ 自动退役（`hit_count==0` 且距建档/末次命中 ≥ N 周）。

    Args:
        rules: 规则库（原地语义由调用方决定——本函数返回新列表，不改入参）。
        weeks: 零命中退役阈值（周；env QD_LEARNED_RETIRE_WEEKS 由调用方注入）。
        now: 当前时间（epoch 秒）。

    Returns:
        (rules_after, retired_ids)。退役项 status 置 "retired" + retired_at。
    """
    now = time.time() if now is None else float(now)
    horizon = max(1, int(weeks or 4)) * 7 * 86400
    out: List[dict] = []
    retired: List[str] = []
    for r in rules or []:
        if not isinstance(r, dict):
            continue
        r = dict(r)
        if (r.get("status") != _STATUS_RETIRED
                and int(r.get("hit_count") or 0) == 0):
            base = _parse_iso(r.get("last_hit_at") or r.get("created_at"))
            if base is not None and (now - base) >= horizon:
                r["status"] = _STATUS_RETIRED
                r["retired_at"] = _now_iso(now)
                retired.append(str(r.get("id") or ""))
        out.append(r)
    return out, retired


# ── 审查队列的读写（唯一 IO）────────────────────────────────────────────────
def _store_path():
    from ...paths import anchored_path
    return anchored_path("QD_LEARNED_RULES_FILE", "tmp/anti_pattern_candidates.jsonl")


def _env_int(name: str, default: int) -> int:
    try:
        return int((os.getenv(name) or "").strip() or default)
    except (TypeError, ValueError):
        return default


def load_candidates() -> List[dict]:
    """读审查队列（坏行跳过，fail-open）。"""
    try:
        from ...utils.jsonl_io import read_jsonl
        return [r for r in read_jsonl(_store_path()) if isinstance(r, dict)]
    except Exception:  # noqa: BLE001
        return []


def save_candidates(rules: List[dict]) -> None:
    """整写审查队列（原子写；空库也落空文件，避免下次读旧残）。"""
    from ...utils.jsonl_io import write_jsonl_atomic
    write_jsonl_atomic(_store_path(), list(rules or []))


def store_config() -> dict:
    """store 相关的 env 配置（集中一处，脚本与模块同口径）。"""
    return {
        "min_support": _env_int("QD_LEARNED_MIN_SUPPORT", 2),
        "retire_weeks": _env_int("QD_LEARNED_RETIRE_WEEKS", 4),
        "max_rules": _env_int("QD_LEARNED_RULES_MAX", 200),
    }