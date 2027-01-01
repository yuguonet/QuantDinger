# -*- coding: utf-8 -*-
"""metrics —— 提智度量骨架（路线图 0-2，2026-12-15）。

**度量先行**（路线图硬约束 4）：读数没有的改动不做。骨架 = 每个 run 落一行日更
JSONL（`data/metrics/daily_metrics.jsonl`，持久化运行产物目录），五指标由 `scripts/metrics_readout.py`
按 trace 段聚合计算：

  · 候选管线命中率（0-0 口径）：候选池（tool_plan 事件 selected）覆盖最终被用工具
    的比率 + 最终工具覆盖率——**确定性口径，不度量"LLM 选择质量"**（0-0 裁定）；
  · weight 翻转率：weights 表 layer=skill 的 weight 变动（需 DB，无 DB 时读数脚本
    显式标注不可用，不冒充）；
  · grounding 拦截率：status=grounding_failed / 总 run；
  · 案例命中率：案例记忆命中注入的 run 占比（trace case 事件，无则显式 0）；
  · claim 抽取丢弃率：intake claims>0 段中 ClaimLLM 丢弃条数 / 抽出条数
    （trace claim 事件，无则显式 None——不冒充 0）。

五指标均可从 trace + 本 JSONL 计算——无采集点改行为（fail-open，绝不阻断主链）。
"""
from __future__ import annotations
from ..paths import metrics_dir

import time
from pathlib import Path

_METRICS_DIR = metrics_dir()
_DAILY = _METRICS_DIR / "daily_metrics.jsonl"
# 公共导出：消费方（读数脚本等）统一引用此路径，避免各自硬编码导致迁移漏改。
# 目录单一事实源 = paths.metrics_dir()（迁移目录只改 paths 一处，2027-01-01 收敛）。
DAILY_METRICS_PATH = _DAILY


def _ensure_dir() -> None:
    try:
        _METRICS_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


def capture_run_metrics(run_id: str, status: str = "", steps: int = 0,
                        tokens: int = 0, cached: int = 0,
                        domain_mismatch: int = 0, session_domains=None) -> None:
    """每 run 收尾落一行（aftercare _collect 调用——fail-open 绝不阻断主链）。

    只落**可得字段**（run_id/status/steps/tokens/cached/cache_hit_rate/ts）；
    其余指标由读数脚本按 trace 聚合——采集点零行为风险（不改 trace 事件、不依赖 DB）。

    W-09（2026-12-26）：补 `tokens/cached/cache_hit_rate`。此前缓存只进 trace 单行，
    日更 JSONL 里没有 ⇒ "改提示词/改工具目录是否提升前缀缓存"无法按天看趋势。
    `cache_hit_rate = cached/total`，total 含输出 ⇒ 口径是**下界**，趋势可用、绝对值偏保守。

    B'（2026-12-26 用户裁定）：补 `domain_mismatch`（本轮"路由域与实际成功调用的工具域
    不一致"的次数，只观测不改路由）与 `session_domains`（会话级域画像，仅观测，不参与
    卡片装配）——用于先量化"域判错到底多频繁"，再决定是否上单规划契约。
    """
    try:
        _ensure_dir()
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "run_id": str(run_id or ""),
            "status": str(status or ""),
            "steps": int(steps or 0),
            "tokens": int(tokens or 0),
            "cached_tokens": int(cached or 0),
            "cache_hit_rate": (round(int(cached or 0) / int(tokens), 4)
                               if int(tokens or 0) else None),
            "domain_mismatch": int(domain_mismatch or 0),
            "session_domains": list(session_domains or []),
        }
        # 写侧单源（v51 守卫同口径）：append_jsonl 持锁——并发采集不交错半行。
        from ..utils.jsonl_io import append_jsonl as _app
        _app(_DAILY, [row])
    except Exception:
        pass


def read_daily(days: int = 30) -> list:
    """读数脚本用：最近 N 天日更行（按 ts 过滤；无/坏 ts 的行保留不静默丢）。

    旧实现忽略 ``days`` 且取文件**前** 2000 行（追加文件的头部=最老），调用方
    当"最近 N 天"用 ⇒ 观测失真（P2-6，2026-12-20）。
    """
    try:
        # 单源（v51 守卫）：JSONL 行循环读取统一走 utils.jsonl_io——
        # 本模块自造 splitlines 循环被 test_v51 test_read_jsonl_is_single_implementation 守卫打回。
        from ..utils.jsonl_io import read_jsonl
        rows = read_jsonl(_DAILY)
    except Exception:
        return []
    try:
        from datetime import datetime, timedelta
        n = max(1, int(days or 0))
        cutoff = datetime.now() - timedelta(days=n)
        kept = []
        for row in rows:
            ts = str((row or {}).get("ts") or "")
            try:
                dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S")
            except Exception:
                kept.append(row)          # 无/坏 ts：保留（读数不静默丢行）
                continue
            if dt >= cutoff:
                kept.append(row)
        # 追加文件按时间升序：截尾保留最近 2000 行（旧实现截头 = 最老 2000 行）。
        return kept[-2000:]
    except Exception:
        return rows[:2000]
