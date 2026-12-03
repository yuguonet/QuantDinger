"""GBDT tail-scores tool exposed to the agent tool face.

接入说明(2026-12-03 R1):本工具原本已注册 finance 域但 PRESELECT_META 缺失导致
预选目录不可见、system prompt 无指令，模型根本不知道它存在。本次 R1 修一条：
1) 加 PRESELECT_META 让预选目录可见(全市场事前粗筛排序的现成出口);
2) 在 qd_system.txt 加「排序势指令」让模型在给出候选池/个股结论时主动调本工具
   取宇宙名次分——模型 edge 在排序而非方向命中(RankIC 0.162,已证实),排序势
   是把已证实的 edge 转成可消费信号的最小路径。
"""
from __future__ import annotations

from typing import Dict

from ...log import logger
from ...wheels.gbdt_tail.score import compute_scores
from .._preselect_meta import PreselectMeta  # noqa: E402

# 预选可见性声明:screen 域内候选序位 2(search_stocks=0, get_screener_presets=4,
# get_market_overview=5),排序证据介乎中间。工具名只住本文件,域→候选表由注册表派生。
PRESELECT_META: Dict[str, PreselectMeta] = {
    "get_tail_scores": PreselectMeta(domains=(("screen", 2),)),
}


def get_tail_scores(date: str = "", k: int = 200, universe: str = "", detail: str = "compact") -> dict:
    """Get daily GBDT coarse-screen top-K tail scores from local DB (read-only).

    Args:
        date: target trading day YYYY-MM-DD; empty means the latest available day
        k: number of top-ranked stocks to return
        universe: optional comma-separated board filter among main,gem,star,bse
        detail: "compact" returns rank/code/score/tradable; "full" returns all row fields

    Returns:
        dict: as_of, top_k, rows[compact or full],
            meta{model_ver,caliber,universe,missing,cache_hit,error}
    """
    try:
        result = compute_scores(as_of=date or None, top_k=k, universe=universe)
        if str(detail).lower() != "full":
            result["rows"] = [{key: row[key] for key in ("rank", "code", "score", "tradable")}
                              for row in result["rows"]]
        return result
    except Exception as exc:
        logger.warning("[get_tail_scores] failed: %s", exc)
        return {"as_of": date, "top_k": k, "rows": [],
                "meta": {"error": f"{type(exc).__name__}: {exc}"}}
