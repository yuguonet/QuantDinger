# -*- coding: utf-8 -*-
"""metrics —— 提智度量骨架（路线图 0-2，2026-12-15）。

**度量先行**（路线图硬约束 4）：读数没有的改动不做。骨架 = 每个 run 落一行日更
JSONL（`tmp/metrics/daily_metrics.jsonl`），五指标由 `scripts/metrics_readout.py`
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
from ..paths import AGENT_ROOT, backend_root

import time
from pathlib import Path

_METRICS_DIR = AGENT_ROOT / "tmp" / "metrics"
_DAILY = _METRICS_DIR / "daily_metrics.jsonl"


def _ensure_dir() -> None:
    try:
        _METRICS_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


def capture_run_metrics(run_id: str, status: str = "", steps: int = 0) -> None:
    """每 run 收尾落一行（aftercare _collect 调用——fail-open 绝不阻断主链）。

    只落**可得字段**（run_id/status/steps/ts）；五指标由读数脚本按 trace 聚合——
    采集点零行为风险（不改 trace 事件、不依赖 DB）。
    """
    try:
        _ensure_dir()
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "run_id": str(run_id or ""),
            "status": str(status or ""),
            "steps": int(steps or 0),
        }
        # 写侧单源（v51 守卫同口径）：append_jsonl 持锁——并发采集不交错半行。
        from ..utils.jsonl_io import append_jsonl as _app
        _app(_DAILY, [row])
    except Exception:
        pass


def read_daily(days: int = 30) -> list:
    """读数脚本用：最近 N 天日更行。"""
    try:
        # 单源（v51 守卫）：JSONL 行循环读取统一走 utils.jsonl_io——
        # 本模块自造 splitlines 循环被 test_v51 test_read_jsonl_is_single_implementation 守卫打回。
        from ..utils.jsonl_io import read_jsonl
        return read_jsonl(_DAILY)[:2000]
    except Exception:
        return []
