# -*- coding: utf-8 -*-
"""finance 域 claim 追责判定（resolver）——原 `chain/resolver.py::_resolve_finance`（2027-01-01 迁移）。

【为什么在 pack 里】`_resolve_finance` 是 A 股 outcome 判定实现（退市/长期停牌单列、
横截面分位判定基准、双窗口标签）——按约束 #2 反领域耦合，它不能住主框架 `chain/`。
原 `chain/resolver.py` 的 `_RESOLVERS = {"finance": _resolve_finance}` 字面量亦已删除，
改为 `PACK_BINDINGS["finance"]["resolver"]` 绑定（`chain/resolver.py::resolve_claim` 经
`wiring.resolve(dom, "resolver")` 分派）。

【依赖注入】pack 禁反向 import 消费层 `chain`（pack_lint 依赖面），故判定要用的框架
机制全部由调用方经 `deps` 传入（`chain/resolver.py::_resolver_deps()`）：
  deps = {
    "fetch_actual", "compute_deviation", "verdict_by_rule", "judge_one",
    "rank_of", "hold_days", "verdict_score", "judge_stats",
  }

【行为】与迁移前 `_resolve_finance` 逐行等价（只是把直接调用换成 `deps` 取用）。
"""
from __future__ import annotations

import os
from datetime import date
from typing import Any, Dict, Optional

from ...log import logger
from ...utils.env_helpers import _warn_once


def resolve_finance(claim: Dict[str, Any], exec_date: Optional[date],
                    use_judge: bool,
                    deps: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """A 股 outcome 判定（原 `chain/resolver.py::_resolve_finance` 原样迁入）。"""
    d = deps or {}
    fetch_actual = d["fetch_actual"]
    compute_deviation = d["compute_deviation"]
    verdict_by_rule = d["verdict_by_rule"]
    judge_one = d["judge_one"]
    rank_of = d["rank_of"]
    hold_days = d["hold_days"]
    verdict_score = d["verdict_score"]
    judge_stats = d.get("judge_stats")

    actual = fetch_actual(claim.get("subject") or "", claim.get("subject_kind") or "",
                          claim.get("horizon") or "T+3", exec_date)
    if not actual:
        return {"actual": {}, "deviation": {}, "verdict": "undecidable",
                "verdict_score": None, "attribution": "data_missing",
                "attribution_note": f"取不到真实数据（subject={claim.get('subject')}, "
                                    f"kind={claim.get('subject_kind')}）",
                "resolver_kind": "market_data", "sampled": False}

    # 退市 / 长期停牌单列（G18 ⇒）：防幸存者偏差
    # 判据必须**两条同时成立**（误判代价不对称，宁可漏判不可错判）：
    #   ① 重试已耗尽：verify_fail_count >= QD_CLAIM_MAX_RETRY（默认 5）
    #   ② 最后一根 K 线距今超过 QD_DELISTED_STALE_DAYS 个自然日（默认 15）
    # 只满足 ① = 数据缺口 ⇒ 保持 undecidable 继续重试（不占真实战绩）；
    # 只满足 ② = 可能只是数据源延迟 ⇒ 同样不判。
    # ★ verdict_score 必须是 0.0 而不是 None：None 在 weight_feed 里不计入，
    #   等于把最差的尾巴又丢回去了，修了和没修一样。
    _max_retry = int(os.getenv("QD_CLAIM_MAX_RETRY", "5"))
    _stale_days = int(os.getenv("QD_DELISTED_STALE_DAYS", "15"))
    # 观测开关（2027-01-02）：默认 =1 写入 delisted（既有闭包测试 test_v5_p0_closure /
    # test_v9_resolution_payload 钉的就是「重试耗尽+数据陈旧 ⇒ 判 delisted」）；
    # 设 QD_DELISTED_ENFORCE=0 退回观测模式（只 warn 不写库），供上线初期抽查命中票
    # 是否真退市。判据②已改读 last_bar_date（见下），误判风险已消除。
    _enforce = (os.getenv("QD_DELISTED_ENFORCE") or "1").strip().lower() not in (
        "0", "false", "no", "off")
    _fail_n = int(claim.get("verify_fail_count") or 0)
    # ★ 判据②（2027-01-02 修）：读**最后一根真实 K 线**日期 `last_bar_date`
    #   （`evaluator._get_actual_return` 从 klines[-1] 取的）。
    #   旧实现读 `actual.get("as_of")` —— 它是 `_window` 的 `exit_date`（= 退出 bar 的日期；
    #   数据完整时就是**计划退出日 T+N**）⇒ 对任何到期已久的 claim 恒 >15 天，
    #   与退市无关（会把正常股误判 delisted）。`as_of` 仅作旧数据兜底。
    _last_kline = str(actual.get("last_bar_date") or actual.get("as_of") or "")[:10]
    if _fail_n >= _max_retry and _last_kline:
        try:
            if (date.today() - date.fromisoformat(_last_kline)).days > _stale_days:
                _note = (
                    f"重试耗尽（{_fail_n} 次）且最后 K 线 {_last_kline} 距今超过 "
                    f"{_stale_days} 天：判定退市 / 长期停牌，按最差路径计入"
                    f"（防幸存者偏差，v4 G18）")
                if not _enforce:
                    # 观测期：只告警不写 delisted（按方案先抽查命中票是否真退市）
                    logger.warning(
                        "[delisted-would-fire] claim=%s subject=%s last_bar=%s fail_n=%s %s",
                        claim.get("id"), claim.get("subject"), _last_kline, _fail_n, _note)
                else:
                    return {
                        "actual": {k: (v.isoformat() if isinstance(v, date) else v)
                                   for k, v in actual.items()},
                        "deviation": {}, "verdict": "delisted",
                        "verdict_score": verdict_score["delisted"],
                        "attribution": "delisted",
                        "attribution_note": _note,
                        "resolver_kind": "market_data", "sampled": False,
                    }
        except (ValueError, TypeError) as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
            _warn_once("finance/resolver.py:80", "【finance/resolver.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)

    # 视界门②（G0 Bug C）：窗口被截断**不得定论**（ports evaluator.py:260-267）
    #   数据不足（长期停牌/退市/数据缺口/提前扫描）时 _get_actual_return 会用
    #   最后一根 K 线交卷。若不拦，T+N 标签会静默缩成更短窗口，而事后无法识别。
    #   语义选择：仍归 data_missing（与旧链路 `_bump_eval_failure` 一致）
    #   ⇒ 由 account_store 的重试治理累积次数，**不终态化**，不占真实战绩。
    if actual.get("truncated"):
        return {"actual": {k: (v.isoformat() if isinstance(v, date) else v)
                            for k, v in actual.items()},
                "deviation": {}, "verdict": "undecidable", "verdict_score": None,
                "attribution": "data_missing",
                "attribution_note": (
                    "窗口被截断（实际持有 %s 根 < 应有 %s 根）：数据未走完，"
                    "不得定论（视界门②）"
                    % (actual.get("hold_days"), actual.get("hold_days_expected"))),
                "resolver_kind": "market_data", "sampled": False}

    dev = compute_deviation(claim, actual)
    # 排序型判定基准：主窗口横截面分位统计
    _rank = rank_of(claim, exec_date, claim.get("horizon") or "T+3")
    if _rank is not None and (dev.get("direction") or {}).get("hit") is not None:
        dev.setdefault("direction", {})["rank"] = _rank   # 审计留痕
    out = verdict_by_rule(claim, actual, dev, rank=_rank)
    # 双窗口独立判定：每个观测点各判一份，挂 deviation.windows
    #    ★ 主 verdict 仍只取主窗口（G24：一 claim 一票）；附加窗口的 verdict
    #      供分层诊断（短期反转/趋势型信号区分），不进权重。
    _wd: Dict[str, Any] = {}
    _today = date.today()
    for _lab, _wa in (actual.get("windows") or {}).items():
        if not isinstance(_wa, dict) or _wa.get("truncated"):
            continue
        # 附加窗口「未成熟（exit 在未来）」⇒ 跳过：该窗口尚无收盘 K 线，rank 必回退方向
        # （universe_too_small），纯 fail-soft 噪音，且会往 deviation 塞无意义的"未来窗口回退"。
        # 仅作用于附加诊断窗口；主判窗口不受影响（G24 一 claim 一票）。
        if exec_date is not None:
            try:
                from app.utils.trading_calendar import nth_trading_day as _ntd
                _lab_exit = _ntd(exec_date, hold_days(_lab) or 3)
            except Exception:
                _lab_exit = None
            if _lab_exit is not None and _lab_exit > _today:
                continue
        _wdev = compute_deviation(claim, _wa)
        _wrank = rank_of(claim, exec_date, _lab)
        _wv = verdict_by_rule(claim, _wa, _wdev, rank=_wrank)
        _wdev["verdict"] = _wv["verdict"]
        _wdev["verdict_score"] = _wv["verdict_score"]
        _wd[_lab] = _wdev
    if _wd:
        dev["windows"] = _wd
    kind, model, raw = "market_data", "", ""
    sampled = False
    if use_judge and out.get("verdict") != "undecidable":
        j = judge_one(claim, actual, dev)
        if j:
            # ★ 观测：开 judge 不等于该开。这里记录 judge 与规则锚点的
            #   一致率 —— 一致率够高就说明 judge 是白花钱，永远别开；分歧集中在某类
            #   claim 才说明规则有缺口。详情见 chain/judge_stats.py 的阈值表与
            #   "人工校准四步"（当前 human_verdict 列无写入路径，就是留给那一步的）。
            try:
                if judge_stats is not None:
                    judge_stats.record_call()
                    judge_stats.record_result(
                        ok=True,
                        agreed=(j.get("verdict") == out.get("verdict")),
                        claim_type=claim.get("claim_type") or "")
            except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                _warn_once("finance/resolver.py:148", "【finance/resolver.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
            out = {k: j.get(k) for k in ("verdict", "verdict_score", "attribution", "note")}
            kind, model, raw, sampled = "llm_judge", j.get("model", ""), j.get("raw", ""), True
        else:
            try:
                if judge_stats is not None:
                    judge_stats.record_call()
                    judge_stats.record_result(ok=False)
            except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                _warn_once("finance/resolver.py:157", "【finance/resolver.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
    return {"actual": {k: (v.isoformat() if isinstance(v, date) else v)
                       for k, v in actual.items()},
            "deviation": dev,
            "verdict": out.get("verdict") or "undecidable",
            "verdict_score": out.get("verdict_score"),
            "attribution": out.get("attribution") or "",
            "attribution_note": out.get("note") or "",
            "resolver_kind": kind, "resolver_model": model,
            "judge_raw": raw, "sampled": sampled}
