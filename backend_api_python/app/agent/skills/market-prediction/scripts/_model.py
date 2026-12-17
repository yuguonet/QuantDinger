# -*- coding: utf-8 -*-
"""
market-prediction/_model.py — 模型推理层

大盘方向由共享 LLM 研判层基于五维因子事实给出。
保留 p_up/logit/breakdown 输出形状给下游报告层；五维因子仍做加权交叉校验。
"""
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# 已知维度顺序（含 news_stimulus，共五维）。
# 兼容旧调用：factors 里没有 news_stimulus 时按实际出现的维度计算，不强行算作降级。
_KNOWN_DIMENSIONS = (
    "technical", "fund_flow", "sentiment", "valuation", "news_stimulus",
)

_JUDGE_SYSTEM = """你是 A 股大盘研判员。基于五维因子的客观分数，判断大盘次日（T+1）收涨的概率。
【铁律】
1. 只能用 facts 里的因子分数与明细，不自己取数、不推算未给出的量；降级维度的分数不作为证据。
2. p_up 是"次日主要指数收涨"的概率，0~1；证据不足或维度大量降级时向 0.5 收敛。
3. 五维分数是加权综合的技术/资金/情绪/估值/情报信号，彼此冲突时降低 confidence，不要极端下注。
4. direction 三选一：bullish / neutral / bearish；confidence 是"对该判断有多确定"，与 p_up 偏离 0.5 的幅度不是一回事。
5. 只输出研判，不给仓位指令或具体点位。
【输出】严格输出一个 JSON 对象，不要任何额外文字或代码块围栏：
{"p_up":0.0,"direction":"neutral","confidence":0.0}
"""


def _dimensions_in(factors: Dict[str, Any]) -> List[str]:
    return [d for d in _KNOWN_DIMENSIONS if d in factors]


def predict_market_direction(factors: Dict[str, Any]) -> Dict[str, Any]:
    """大盘方向研判：五维因子加权交叉校验 + LLM 基于因子事实给 p_up/direction。

    Returns:
        dict: {
            "p_up", "logit", "direction", "confidence", "breakdown", "exp_ret_bp"
        }
        p_up/direction/confidence 由 LLM 研判给出，因子分作交叉校验。
    """
    try:
        all_dims = _dimensions_in(factors)
        available = factors.get("available_dimensions")
        if available is None:
            available = [
                d for d in all_dims
                if "error" not in factors.get(d, {}).get("details", {})
            ]
        degraded = factors.get("degraded_dimensions") or [
            d for d in all_dims if d not in available
        ]
        if available:
            renorm = sum(float(factors.get(d, {}).get("weight", 0)) for d in available)
            factor_score = sum(
                float(factors.get(d, {}).get("score", 50)) * float(factors.get(d, {}).get("weight", 0))
                for d in available
            ) / renorm if renorm > 0 else 50.0
        else:
            factor_score = 50.0
        factor_p_up = factor_score / 100.0

        from ..._p_up_judge import judge_p_up
        facts = {
            "dimensions": {
                d: {"score": factors.get(d, {}).get("score"),
                    "weight": factors.get(d, {}).get("weight"),
                    "details": factors.get(d, {}).get("details")}
                for d in all_dims
            },
            "available_dimensions": available,
            "degraded_dimensions": degraded,
        }
        verdict = judge_p_up(_JUDGE_SYSTEM, facts, log_tag="market")
        if not verdict.get("ok"):
            raise RuntimeError("LLM研判不可用: %s" % verdict.get("reason"))

        p_up = verdict["p_up"]
        direction = verdict["direction"]
        judge_conf = verdict.get("confidence")

        total_dims = len(all_dims) or len(_KNOWN_DIMENSIONS)
        factor_completeness = len(available) / float(total_dims)
        consistency = 1.0 - abs(p_up - factor_p_up)
        if degraded:
            consistency *= factor_completeness
        base = judge_conf if judge_conf is not None else consistency
        confidence = base * 0.6 + factor_completeness * 0.4
        confidence = max(0.1, min(0.95, confidence))

        exp_ret_bp = verdict.get("exp_ret_bp")
        breakdown = {
            "source": "llm_judge",
            "factor_p_up": round(factor_p_up, 4),
            "factor_score": round(factor_score, 1),
            "consistency": round(consistency, 3),
            "factor_completeness": round(factor_completeness, 3),
            "available_dimensions": available,
            "degraded_dimensions": degraded,
            "judge_confidence": judge_conf,
            "factor_details": {
                d: factors.get(d, {}).get("score") for d in all_dims
            },
        }

        return {
            "p_up": round(p_up, 4),
            "logit": round(_p_to_logit(p_up), 4),
            "direction": direction,
            "confidence": round(confidence, 3),
            "breakdown": breakdown,
            "exp_ret_bp": exp_ret_bp,
        }

    except Exception as e:
        logger.error("[market-prediction] predict_market_direction failed: %s", e)
        return {
            "p_up": 0.5,
            "logit": 0.0,
            "direction": "neutral",
            "confidence": 0.0,
            "breakdown": {"source": "llm_judge", "error": str(e)},
            "exp_ret_bp": 0.0,
        }


def _p_to_logit(p: float) -> float:
    """概率转 logit（输出形状兼容下游报告层）。"""
    import math
    p = max(0.001, min(0.999, p))
    return math.log(p / (1 - p))


def _compute_factor_completeness(factors: Dict[str, Any]) -> float:
    """计算因子完整度（0-1）"""
    dims = ["technical", "fund_flow", "sentiment", "valuation"]
    complete = 0
    for dim in dims:
        detail = factors.get(dim, {}).get("details", {})
        if detail and "error" not in detail:
            complete += 1
    return complete / len(dims)


def assess_model_health() -> Dict[str, Any]:
    """
    评估模型健康度。

    Returns:
        dict: {
            "drift_alert": bool,
            "signal_decay": bool,
            "ic_rolling_mean": float,
            "last_retrain": str,
        }
    """
    try:
        import json
        from pathlib import Path

        monitor_file = Path("data/market_prediction/model_health.json")
        if monitor_file.exists():
            with open(monitor_file, "r", encoding="utf-8") as f:
                return json.load(f)

        return {
            "drift_alert": False,
            "signal_decay": False,
            "ic_rolling_mean": None,
            "last_retrain": "unknown",
            "feature_psi": None,
            "prediction_stability": None,
            "data_status": "unavailable",
            "note": "模型监控数据未接入（data/market_prediction/model_health.json 不存在）；健康指标为空，非实测",
        }

    except Exception as e:
        logger.warning("[market-prediction] model health check failed: %s", e)
        return {
            "drift_alert": False,
            "signal_decay": False,
            "ic_rolling_mean": None,
            "last_retrain": "unknown",
            "data_status": "unavailable",
            "note": "模型监控读取失败: %s" % e,
        }
