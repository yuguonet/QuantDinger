# -*- coding: utf-8 -*-
"""Intake — 追责入库的唯一入口（闸门 → 提取 → 落库），v1.1。

调用方**只**用 `record_decision()`；闸门、提取、落库的细节不对外暴露。

【修正① 落在哪（不追责的不入库）】
  闸门在**写库之前**。不通过的决策一行都不写（不是"写进去再标 claim_count=0"）。
  漏追责可接受（慢调），脏数据不行。闸门结果以 logger.debug 留痕 + 返回 reason，
  便于回溯"这条为什么没进"。

【全链路 fail-open】
  追责是旁路：任何异常都**不许**影响主对话。`record_decision` 永不抛异常。

【时间基准（exec_date）—— 缺省即不追责】
  exec_date 是**该条回答的生成日**，不是"现在"。到期日（due_date）由它按交易日历
  推出第 N 个交易日，基准错一天，整条 claim 的结算窗口就整体偏移。
    · 实时链路：传 `current_data_day()`（回答当场生成，等同当前数据日）
    · 历史回放：传该记录的**保存时间**（会话/消息的 created_at 所在数据日）
  拿不到可靠基准时**不猜**：`claims.due_date_of` 会退到 `date.today()`，若在回放时
  触发，就是把三天前的判断按今天重新计时——结果必错且无声。因此这里把缺失
  exec_date 当作追责前置条件不成立：整条不落库（reason=`exec_date_unknown`），
  宁可漏掉，不能错了。

【用户维度（2026-10-15 用户裁定，长期有效）】
  闭环/问责与**用户无关**：decisions/claims/resolutions 全链**没有 user_id 列**，
  也不建注入链路——是有意设计，不是漏字段、更不是待修 bug。
  session_id 由调用方透传，仅作弱关联/排查线索：Flask 层带 `user:<uid>:` 命名
  空间前缀；exp_grind/cron 传合成 sid；直接调用不传 = 空串。**空或合成的
  session_id 放行即可**，勿按"丢了用户身份"去补注入链（旧 M4 同族，已裁定搁置）。
"""
from __future__ import annotations

import os
import re
import time as _time
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from ..log import logger

# 域策略缓存：避免每轮对话都查库（策略极少变，60s 足够）
_POLICY_CACHE: Dict[str, Any] = {"ts": 0.0, "policy": None}
_POLICY_TTL = 60.0

# 病D：从 claim.subject 提取 6 位证券代码（与 c3p._CODE_RE 同口径；不复用私有符号）
_SUBJECT_CODE_RE = re.compile(r"(\d{6})")


def _inject_tool_probs(claims: List[Dict[str, Any]],
                       tool_probs: Optional[Dict[Tuple[str, str], Dict[str, Any]]]
                       ) -> List[Dict[str, Any]]:
    """把本轮工具产出的标定概率注入 direction claim（工作流2·病D根因修复）。

    【为什么需要】旧口径只从 LLM 回答文本解析概率（把握括注 / P(T+N涨)=），覆盖率
    仅 ~10%；工具返回的 c3p 标定概率没有结构化进入 claim ⇒ 概率指标在 10% 样本上
    瞎评，且 T+3/T+5 的 heuristic 过度自信无法被 calibrated 覆盖。本函数把
    `host._qd_pred_probs`（领域工具旁路填充的通用 dict）按 (code, horizon) 匹配
    注入，不依赖 LLM 文本回显。

    【口径（与 claims.py:748-759 文本解析一致，不双标）】
      · 只匹配 direction claim；level 等不注入。
      · 仅 bullish 注入：p_up 是「涨」概率，bearish 语义不等价（宁漏不脏）。
      · 已有 p_source=calibrated 的不覆盖（文本解析优先，保持原口径）。
      · source 必须合法（在 prediction_contract.PROBABILITY_SOURCES 内），否则不注入
        （避免 unknown_p_source 让概率作废还不如没有）。

    【fail-open】无 tool_probs / 解析异常 ⇒ 原样返回，绝不阻断落库。
    """
    if not claims or not tool_probs:
        return claims
    try:
        from .prediction_contract import PROBABILITY_SOURCES
        for c in claims:
            if not isinstance(c, dict):
                continue
            if str(c.get("claim_type") or "") != "direction":
                continue
            pred = c.get("predicted")
            if not isinstance(pred, dict):
                continue
            if str(pred.get("p_source") or "") == "calibrated":
                continue   # 文本已解析出标定概率，不覆盖
            if str(pred.get("dir") or "") != "bullish":
                continue   # p_up 是涨概率，bearish 不注入
            m = _SUBJECT_CODE_RE.search(str(c.get("subject") or ""))
            if not m:
                continue
            hit = tool_probs.get((m.group(1), str(c.get("horizon") or "")))
            if not isinstance(hit, dict):
                continue
            src = str(hit.get("source") or "")
            if src not in PROBABILITY_SOURCES:
                continue
            p = hit.get("p")
            if not isinstance(p, (int, float)) or not (0.0 <= float(p) <= 1.0):
                continue
            pred["p"] = round(float(p), 4)
            pred["p_source"] = src
            pred["p_target"] = "up"
            pred["p_horizon"] = str(c.get("horizon") or "")
    except Exception:  # noqa: BLE001 —— 注入是旁路，绝不阻断落库
        pass
    return claims


def _llm_claims_enabled() -> bool:
    """claim 抽取走 LLM 通道（默认开）。`QD_CLAIM_LLM=0` 回退纯规则抽取。"""
    return str(os.getenv("QD_CLAIM_LLM", "1")).strip().lower() not in (
        "0", "false", "off", "no")


def _policy() -> Dict[str, Dict[str, Any]]:
    now = _time.time()
    if _POLICY_CACHE["policy"] and now - float(_POLICY_CACHE["ts"] or 0) < _POLICY_TTL:
        return _POLICY_CACHE["policy"]
    try:
        from .account_store import load_domain_policy
        pol = load_domain_policy()
    except Exception as e:
        logger.debug("[Intake] 读域策略失败，用内置默认: %s", e)
        from .claims import DOMAIN_POLICY
        pol = dict(DOMAIN_POLICY)
    _POLICY_CACHE["policy"] = pol
    _POLICY_CACHE["ts"] = now
    return pol


def _freeze_snapshot(*, decision_id: int, domain: str, model: str,
                     exec_date: date, context: Dict[str, Any],
                     claim_ids: List[Optional[int]],
                     claims: List[Dict[str, Any]]) -> Optional[str]:
    """决策生成后立刻冻结快照并落库；失败只影响冻结，不影响主链路。"""
    try:
        from . import prediction_contract as _pc
        from . import evaluation_store as _evs
        from . import condition_atoms as _ca
        ctx = context or {}
        # Xₜ 市场状态原子（第 0 步）：决策时点可见的最近收盘帧
        _atoms = _ca.collect_atoms(exec_date)
        _ckey = ""
        _adata: Dict[str, Any] = {}
        if isinstance(_atoms, dict):
            from . import evidence as _ev
            _ckey = _ev.condition_key(None, {"regime": _atoms.get("regime"),
                                            "vol_bucket": _atoms.get("vol_bucket")})
            _adata = {"atoms": _atoms,
                     "source_available_at": _atoms.get("data_day") or ""}
        claim_snaps = []
        for cid, claim in zip(claim_ids, claims):
            if not cid or not isinstance(claim, dict):
                continue
            p = claim.get("predicted") or {}
            if not isinstance(p, dict):
                p = {}
            claim_snaps.append(_pc.build_snapshot(
                decision_id=decision_id, claim_id=cid,
                subject=claim.get("subject") or "",
                subject_kind=claim.get("subject_kind") or "",
                horizon=claim.get("horizon") or "",
                prediction_target="direction", as_of=exec_date,
                data_as_of=exec_date, model_name=model,
                prompt_sha=ctx.get("prompt_sha") or "",
                skill_id=ctx.get("skill_id") or "",
                skill_version=ctx.get("skill_version") or "",
                tool_chain=ctx.get("tool_chain"),
                tool_chain_sha=ctx.get("tool_chain_sha") or "",
                experience_bundle_id=ctx.get("experience_bundle_id") or "",
                experience_bundle_sha=ctx.get("experience_bundle_sha") or "",
                experience_injection_ids=ctx.get("experience_injection_ids") or (),
                label_rule_version=_evs.OUTCOME_POLICY_VERSION,
                probability_source=p.get("p_source") or "",
                probability_target=p.get("p_target") or "",
                probability_horizon=p.get("p_horizon") or "",
                predicted_probability=p.get("p"),
                predicted_direction=p.get("dir") or "",
                condition_key=_ckey,
                adapter_data=_adata,
                entry_rule=ctx.get("entry_rule") or "",
                entry_price=ctx.get("entry_price"),
                stop_rule=ctx.get("stop_rule") or "",
                stop_price=ctx.get("stop_price"),
                target_rule=ctx.get("target_rule") or "",
                target_price=ctx.get("target_price"),
                is_actionable=bool(ctx.get("is_actionable", False))))
        head = claim_snaps[0] if claim_snaps else {}
        snap = _pc.build_snapshot(
            decision_id=decision_id, subject=head.get("subject") or "",
            subject_kind=head.get("subject_kind") or "",
            horizon=head.get("horizon") or "",
            prediction_target="direction", as_of=exec_date,
            data_as_of=exec_date, model_name=model,
            prompt_sha=ctx.get("prompt_sha") or "",
            skill_id=ctx.get("skill_id") or "",
            skill_version=ctx.get("skill_version") or "",
            tool_chain=ctx.get("tool_chain"),
            tool_chain_sha=ctx.get("tool_chain_sha") or "",
            experience_bundle_id=ctx.get("experience_bundle_id") or "",
            experience_bundle_sha=ctx.get("experience_bundle_sha") or "",
            experience_injection_ids=ctx.get("experience_injection_ids") or (),
            experience_snapshot_at=ctx.get("experience_snapshot_at"),
            label_rule_version=_evs.OUTCOME_POLICY_VERSION,
            query_type=domain, entry_rule=ctx.get("entry_rule") or "",
            entry_price=ctx.get("entry_price"), stop_rule=ctx.get("stop_rule") or "",
            stop_price=ctx.get("stop_price"), target_rule=ctx.get("target_rule") or "",
            target_price=ctx.get("target_price"),
            condition_key=_ckey,
            adapter_data=_adata,
            is_actionable=bool(ctx.get("is_actionable", False)),
            claim_snapshots=claim_snaps)
        _evs.save_decision_snapshot(
            decision_id=int(decision_id), snapshot=snap, domain=domain,
            contract_version=_pc.CONTRACT_VERSION)
        return str(snap.get("snapshot_sha") or "")
    except Exception as e:
        logger.warning("[Intake] 决策快照冻结跳过: %s: %s", type(e).__name__, e)
        return None


def _persist_decision(*, session_id: str = "", trace_root_id: Optional[int] = None,
                      run_id: str = "", domain: str = "", intent: str = "",
                      user_query: str = "", answer: str = "", model: str = "",
                      total_tokens: int = 0, latency_ms: int = 0,
                      gate_reason: str = "", claims: Optional[List[Dict[str, Any]]] = None,
                      extractor_ver: str = "", exec_date: Optional[date] = None,
                      snapshot_context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """闸门后的统一落库段（decision → claims → 快照 → 汇总）。

    `record_decision`（收尾，LLM 优先）与 `record_delivery_claims`（交付时，
    规则通道零 LLM）共用本段——两处各写一遍必然漂移（等长同序契约、快照冻结、
    汇总反算都在这里）。
    """
    from . import claims as _claims
    from . import account_store as _as
    extracted = list(claims or [])
    decision_id = _as.save_decision(
        session_id=session_id, trace_root_id=trace_root_id, run_id=run_id,
        domain=domain, intent=intent, user_query=user_query, answer=answer,
        model=model, total_tokens=total_tokens, latency_ms=latency_ms,
        gate_ver=_claims.GATE_VER, gate_reason=gate_reason)
    if not decision_id:
        return {"tracked": False, "reason": "save_decision_failed",
                "decision_id": None, "claim_ids": [], "claims": extracted,
                "snapshot_sha": ""}
    ids = _as.save_claims(decision_id, extracted, extractor_ver=extractor_ver)
    snapshot_sha = ""
    if exec_date is not None:
        snapshot_sha = _freeze_snapshot(
            decision_id=int(decision_id), domain=domain, model=model,
            exec_date=exec_date, context=snapshot_context or {},
            claim_ids=ids, claims=extracted) or ""
    try:
        _as.refresh_decision_summary(decision_id)
    except Exception:
        pass
    logger.info("[Intake] 入库 decision=%s domain=%s claims=%d",
                decision_id, domain, len(ids))
    # claim_ids 与 claims 等长同序；None 位＝该条未落库，下游 c3p 会跳过归因。
    # 这里必须显式记一笔——否则"抽取成功但没入库"会完全静默。
    _miss = sum(1 for i in ids if i is None)
    if _miss:
        logger.warning("[Intake] decision=%s 有 %d/%d 条 claim 未落库(跳过归因)",
                       decision_id, _miss, len(ids))
    return {"tracked": True, "reason": gate_reason, "decision_id": decision_id,
            "claim_ids": ids, "claims": extracted, "snapshot_sha": snapshot_sha}


def record_decision(*, user_query: str, answer: str, session_id: str = "",
                    trace_root_id: Optional[int] = None, run_id: str = "",
                    model: str = "", total_tokens: int = 0, latency_ms: int = 0,
                    intent: str = "", exec_date: Optional[date] = None,
                    snapshot_context: Optional[Dict[str, Any]] = None,
                    tool_probs: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None
                    ) -> Dict[str, Any]:
    """一条问答结束后调用：过闸门 → 抽 claim → 落库。

    `exec_date` 必为**回答生成日**（实时=`current_data_day()`，历史回放=记录保存
    时间的数据日）。缺失时不做抽取也不落库——无基准日即无法定义到期日，宁可漏掉。

    Returns:
        {"tracked": bool, "reason": str, "domain": str,
         "decision_id": Optional[int], "claim_ids": list, "claims": list,
         "elapsed_ms": float}

        ★ `claims` 是**抽取出的 claim 内容**（与 `claim_ids` 同序），v5 P2 接线加入：
          C3P（`chain/c3p.py`）需要 claim 里的 `subject` / `subject_kind` / `horizon`
    才能算 `p_base` 并按 claim 配对。只有 id 就只能回库再查一遍（多一次往返，
    且顺序没有保证）。**纯增量字段**，不影响既有消费方。

    `snapshot_context` 是调用方在决策当场可见的 prompt/工具链/经验包版本，
    用于 `§5.1` 决策快照冻结；拿不到的字段留空，绝不事后猜测。
    """
    t0 = _time.perf_counter()
    out: Dict[str, Any] = {"tracked": False, "reason": "", "domain": "",
                           "decision_id": None, "claim_ids": [], "claims": [],
                           "extract_channel": "", "snapshot_sha": "",
                           "elapsed_ms": 0.0}
    try:
        from . import claims as _claims
        pol = _policy()
        domain = _claims.classify_domain(user_query, answer)
        out["domain"] = domain

        allow, reason = _claims.intake_gate(user_query, answer, domain, pol)
        out["reason"] = reason
        if not allow:
            logger.debug("[Intake] 闸门拦下(domain=%s, reason=%s) query=%s",
                         domain, reason, (user_query or "")[:60])
            return out

        if exec_date is None:
            out["reason"] = "exec_date_unknown"
            logger.warning("[Intake] 缺基准日(exec_date)，无法定到期日，按宁可漏掉不入库 "
                           "domain=%s query=%s", domain, (user_query or "")[:60])
            return out

        extracted = None
        _rule_fallback = None     # P3·双通道分歧度量：LLM 成功时规则通道也跑一份（只度量不覆盖）
        if _llm_claims_enabled():
            from . import claim_extract_llm as _cll
            extracted = _cll.extract_claims(user_query, answer, domain,
                                            exec_date=exec_date, policy=pol)
            if extracted is not None:
                # 双通道分歧度量（审计 P3#8）：LLM 成功时规则通道也跑——
                # 度量两通道 claim 内容重叠率（提智依据：规则词表要不要扩）。
                # 只度量不覆盖（extracted 保持 LLM 结果），落 metrics JSONL。
                try:
                    _rule_fallback = _claims.extract_claims(
                        user_query, answer, domain, exec_date=exec_date, policy=pol)
                except Exception:
                    _rule_fallback = None
        if extracted is None:
            extracted = _claims.extract_claims(user_query, answer, domain,
                                              exec_date=exec_date, policy=pol)
            out["extract_channel"] = "rule"
            extractor_ver = _claims.EXTRACTOR_VER
        else:
            from .claim_extract_llm import EXTRACTOR_VER as _LLM_VER
            out["extract_channel"] = "llm"
            extractor_ver = _LLM_VER
        # 双通道分歧度量落盘（fail-open——度量是旁路，绝不阻断主链）
        # 仅 channel=llm 时度量（rule 通道是 LLM 失败回退——无 LLM 对照，分歧率无意义）
        try:
            if out.get("extract_channel") == "llm" and _rule_fallback is not None:
                _llm_set = {(str(c.get("claim_type") or ""),
                             str(c.get("subject") or ""),
                             str(c.get("predicted") or ""),
                             str(c.get("horizon") or ""))
                            for c in (extracted or []) if isinstance(c, dict)}
                _rule_set = {(str(c.get("claim_type") or ""),
                             str(c.get("subject") or ""),
                             str(c.get("predicted") or ""),
                             str(c.get("horizon") or ""))
                            for c in _rule_fallback if isinstance(c, dict)}
                _div = 1.0 if not _llm_set and not _rule_set else (
                    1.0 - len(_llm_set & _rule_set) / max(1, len(_llm_set | _rule_set)))
                from ..paths import metrics_dir
                from ..utils.jsonl_io import append_jsonl as _app
                _app(metrics_dir() / "claim_extract_divergence.jsonl", [{
                    "ts": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"),
                    "run_id": str(run_id or ""),
                    "domain": str(domain or ""),
                    "llm_count": len(_llm_set),
                    "rule_count": len(_rule_set),
                    "overlap": len(_llm_set & _rule_set),
                    "divergence_rate": round(_div, 4),
                }])
        except Exception:
            pass
        # 病D：本轮工具标定概率注入 direction claim（结构化，不依赖 LLM 文本回显）
        extracted = _inject_tool_probs(extracted or [], tool_probs)
        _persisted = _persist_decision(
            session_id=session_id, trace_root_id=trace_root_id, run_id=run_id,
            domain=domain, intent=intent, user_query=user_query, answer=answer,
            model=model, total_tokens=total_tokens, latency_ms=latency_ms,
            gate_reason=reason, claims=extracted, extractor_ver=extractor_ver,
            exec_date=exec_date, snapshot_context=snapshot_context)
        out.update(_persisted)
    except Exception as e:                      # 旁路永不阻断主链
        out["reason"] = f"error:{type(e).__name__}"
        logger.warning("[Intake] 追责入库失败(忽略): %s: %s", type(e).__name__, e)
    finally:
        out["elapsed_ms"] = round((_time.perf_counter() - t0) * 1000, 2)
    return out


def record_delivery_claims(*, user_query: str, answer: str, session_id: str = "",
                           run_id: str = "", model: str = "",
                           exec_date: Optional[date] = None,
                           intent: str = "",
                           tool_probs: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None
                           ) -> Dict[str, Any]:
    """交付时**确定性**登记预测 claim（零 LLM，2026-12-28 P0-5 阶段 1）。

    【为什么单独入口】预测句必须可靠进入追责闭环，不能只靠 run 收尾的 LLM 抽取
    （被动、晚一层、可能漏）。本入口只用 `claims.extract_claims` 规则通道 ⇒
    同输入同结果（可复测），且**只在契约格式出现时**登记：
      · `T+1看多(把握65%)`（多周期方向 + 把握括注）
      · `P(T+1涨)=0.62`（标定概率）
    没有契约格式 ⇒ 不写库（reason=`no_contract_forecast`），交回 run 收尾的
    `record_decision`（LLM 优先）按原逻辑处理——避免与非预测类交付抢写。

    【不重复】调用方把返回 acc 交给 `finalize_decision`：收尾链检测到本轮已登记
    就只补成本/冻结快照，不再抽 claim（同一预测入库两次会污染 T+N 回评权重）。

    Returns:
        {"tracked", "reason", "domain", "decision_id", "claim_ids", "claims",
         "snapshot_sha", "elapsed_ms"}
    """
    t0 = _time.perf_counter()
    out: Dict[str, Any] = {"tracked": False, "reason": "", "domain": "",
                           "decision_id": None, "claim_ids": [], "claims": [],
                           "snapshot_sha": "", "elapsed_ms": 0.0}
    try:
        from . import claims as _claims
        domain = _claims.classify_domain(user_query, answer)
        out["domain"] = domain
        # 契约格式闸：无「T+N 方向」也无「契约概率」⇒ 不是可登记的预测句，交回收尾链
        if not (_claims.extract_horizon_directions(answer)
                or _claims.probability_mentions(answer)):
            out["reason"] = "no_contract_forecast"
            return out
        pol = _policy()
        allow, reason = _claims.intake_gate(user_query, answer, domain, pol)
        out["reason"] = reason
        if not allow:
            return out
        if exec_date is None:
            # 同 record_decision：无基准日 ⇒ 到期日无法定义 ⇒ 宁可漏掉不入库
            out["reason"] = "exec_date_unknown"
            return out
        extracted = _claims.extract_claims(user_query, answer, domain,
                                          exec_date=exec_date, policy=pol)
        if not extracted:
            out["reason"] = "no_claim_extracted"
            return out
        # 病D：本轮工具标定概率注入 direction claim（结构化，不依赖 LLM 文本回显）
        extracted = _inject_tool_probs(extracted, tool_probs)
        out.update(_persist_decision(
            session_id=session_id, run_id=run_id, domain=domain, intent=intent,
            user_query=user_query, answer=answer, model=model,
            gate_reason=reason, claims=extracted,
            extractor_ver=_claims.EXTRACTOR_VER, exec_date=exec_date))
    except Exception as e:                      # 旁路永不阻断主链
        out["reason"] = f"error:{type(e).__name__}"
        logger.warning("[Intake] 交付时登记失败(忽略): %s: %s", type(e).__name__, e)
    finally:
        out["elapsed_ms"] = round((_time.perf_counter() - t0) * 1000, 2)
    return out


def finalize_decision(*, acc: Dict[str, Any], exec_date: Optional[date],
                      model: str = "", total_tokens: int = 0, latency_ms: int = 0,
                      snapshot_context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """交付时已登记的决策：补成本 + 冻结快照（**不重复抽 claim**）。

    【为什么需要】交付时（主链）拿不到 token/耗时与经验曝光上下文，它们只在
    run 收尾可得；收尾链若再走 `record_decision` 会重复抽 claim ⇒ 同一预测入库
    两次，T+N 回评与权重统计被双计。本函数把收尾侧该补的两件事补齐后原样返回
    acc（供 C3P 继续消费 decision_id/claim_ids/claims）。
    """
    out = dict(acc or {})
    decision_id = out.get("decision_id")
    if not decision_id:
        return out
    try:
        from . import account_store as _as
        _as.update_decision_cost(int(decision_id), model=model,
                                 total_tokens=total_tokens, latency_ms=latency_ms)
    except Exception as e:
        logger.debug("[Intake] 补写决策成本失败(fail-open): %s: %s",
                     type(e).__name__, e)
    if exec_date is not None:
        try:
            out["snapshot_sha"] = _freeze_snapshot(
                decision_id=int(decision_id), domain=str(out.get("domain") or ""),
                model=model, exec_date=exec_date, context=snapshot_context or {},
                claim_ids=list(out.get("claim_ids") or []),
                claims=list(out.get("claims") or [])) or ""
        except Exception as e:
            logger.debug("[Intake] 冻结快照失败(fail-open): %s: %s",
                         type(e).__name__, e)
    return out
