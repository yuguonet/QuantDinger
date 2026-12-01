# -*- coding: utf-8 -*-
"""
guards.py — cron 字段防线（F6 调度滥用防线 + cron 字段解析唯一真源）

作用：cron 表达式解析/校验、最短间隔（防自打 DDoS）、单用户任务数上限。
     自 `app/agent/cron/guards.py` 迁入 app/tasks（多形态任务调度执行机摘出）。

关键设计 / 坑点（本文件修的缺陷，编号见 cron模块缺陷审计_20261128.md）：
  · M7：**周字段 7=周日归一化为 0**（标准 crontab 语义）。`5-7`→{5,6,0}、
    `1-7`→整周、裸 `7`→{0}。旧实现只收 0-6 并静默丢 7 ⇒ 周日永远漏跑。
    归一化在**展开后**做（v % 7），这样 `5-7` 这类跨 7 的区间才不会被拆坏。
  · L6：**整体拒绝语义**——任一 token 越界/反序区间（`10-5`）/非法 step
    （`/0`）⇒ 整个字段返回 None（表达式被拒），绝不静默丢弃部分值。
    旧实现把 `0 0 15,32 * *` 里的 32 静默剔除、按"15号"收下，用户以为
    生效的部分被悄悄忽略。
  · L5：跨段最小间隔估算——仅当两段的**日/月/周约束集合有交集**时才把两段的
    时间点合并算相邻差；`0 9 * * 1|1 9 * * 2`（周一 9:00 + 周二 9:01）这种
    跨星期错开的合法表达式不再被误杀为"调度过密"。段内估算仍按"每天都有
    触发点"取保守下界（方向安全：只会多拦不会漏拦）。
  · 星期语义：标准 cron 0=周日（本文件展开值即标准语义）；APScheduler 侧的
    0=周一 数字歧义由 scheduler.py 传星期名字绕开，勿在此处"修正"。

来源：OpenClaw assistant / 后端A·多形态任务调度 P0 / 2026-11-28
（迁自 app/agent/cron/guards.py，原作者 cron 重实现 2026-10-19 一系）
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional, Tuple

#: 最短允许间隔（分钟）。低于此值一律拒绝。
MIN_INTERVAL_MINUTES = 5
#: 单用户（单库，本地单租户）最大任务数
MAX_JOBS_PER_USER = 50
#: 允许的 cron 字段 token
_FIELD_RE = re.compile(r"^[0-9*,/\-]+$")


def parse_cron_fields(expr: str) -> Optional[Tuple[Tuple[int, ...], ...]]:
    """解析 5 段 cron 的显式值集合（支持 * , - / 的常用形态）。

    Returns:
        (分, 时, 日, 月, 周) 五元组；**任一字段无法解析/越界/反序 ⇒ None**
        （整体拒绝，L6/M7 语义，绝不部分接受）。
    """
    parts = (expr or "").strip().split()
    if len(parts) != 5:
        return None
    out = []
    for i, p in enumerate(parts):
        vals = _expand_field(p, i)
        if not vals:            # None（非法）或空集 → 整体拒绝
            return None
        out.append(tuple(vals))
    return tuple(out)  # type: ignore


def _expand_field(field: str, idx: int) -> Optional[list]:
    """展开单个 cron 字段为排序后的值列表。

    坑点（M7/L6）：
      · 周字段（idx=4）取值域是 0-7，**7=周日归一化为 0**（v %% 7），
        归一化发生在展开之后，`5-7` 这类区间才正确得到 {0,5,6}。
      · 任何 token 越界、反序区间、step<1 ⇒ 返回 None（整体拒绝），不静默丢值。
    """
    ranges = {
        0: (0, 59), 1: (0, 23), 2: (1, 31), 3: (1, 12),
        4: (0, 7),   # 0-7：7=周日（M7），展开后统一 % 7 归一化
    }
    lo, hi = ranges[idx]
    if not (field or "").strip():
        return None
    acc = set()
    for seg in field.split(","):
        seg = seg.strip()
        if not seg:
            return None                    # 空 token（如 "1,,2"）→ 拒绝
        step = 1
        if "/" in seg:
            seg, st = seg.split("/", 1)
            try:
                step = int(st)
            except Exception:
                return None
            if step < 1:
                return None                # L6："每0分钟" 的 range step=0 一律拒绝
        if seg == "*":
            acc.update(range(lo, hi + 1, step))
        elif "-" in seg:
            a, b = seg.split("-", 1)
            try:
                a, b = int(a), int(b)
            except Exception:
                return None
            if a > b:
                return None                # L6：反序区间（10-5）→ 整体拒绝
            if a < lo or b > hi:
                return None                # L6：越界 → 整体拒绝（不再静默剔除）
            acc.update(range(a, b + 1, step))
        else:
            try:
                v = int(seg)
            except Exception:
                return None
            if v < lo or v > hi:
                return None                # L6：越界 → 整体拒绝
            acc.update(range(v, hi + 1, step) if step > 1 else [v])
    if not acc:
        return None
    if idx == 4:
        # M7：7=周日 → 0（展开后归一化，覆盖 `7` / `5-7` / `1-7` / `*/2` 等形态）
        acc = {v % 7 for v in acc}
    return sorted(acc)


def _seg_time_points(minutes, hours) -> set:
    return {h * 60 + m for h in hours for m in minutes}


def _min_circular_delta(points: set) -> Optional[int]:
    """一组每日时间点（分钟 0-1439）的最小相邻间隔（含跨日回环）。"""
    if not points:
        return None
    ordered = sorted(points)
    if len(ordered) == 1:
        return 1440
    deltas = [ordered[i + 1] - ordered[i] for i in range(len(ordered) - 1)]
    deltas.append(1440 - ordered[-1] + ordered[0])
    return max(1, min(deltas))


def min_interval_minutes(expr: str) -> Optional[int]:
    """估算表达式最小触发间隔（分钟）；无法判定返回 None。

    口径（B2-6 + L5）：
      · 段内：按"每天都有触发点"估算（日/月/周限制只会拉长实际间隔，保守下界，
        方向安全）。
      · 跨段：**仅当两段的日/月/周约束集合有交集**时才合并时间点算相邻差
        （L5：`0 9 * * 1|1 9 * * 2` 这类跨星期错开的合法多段不再被误杀）。
    """
    multi = [e for e in (expr or "").split("|") if e.strip()]
    if not multi:
        return None
    segs = []
    for e in multi:
        fields = parse_cron_fields(e)
        if not fields:
            return None
        segs.append(fields)

    def _date_sets(fields):
        return (set(fields[2]), set(fields[3]), set(fields[4]))

    best = None
    for i, fi in enumerate(segs):
        d = _min_circular_delta(_seg_time_points(fi[0], fi[1]))
        if d is not None:
            best = d if best is None else min(best, d)
        di = _date_sets(fi)
        for fj in segs[i + 1:]:
            dj = _date_sets(fj)
            # L5：日/月/周约束不相交 ⇒ 两段永不相邻，不参与跨段估算
            if not (di[0] & dj[0]) or not (di[1] & dj[1]) or not (di[2] & dj[2]):
                continue
            merged = _seg_time_points(fi[0], fi[1]) | _seg_time_points(fj[0], fj[1])
            d = _min_circular_delta(merged)
            if d is not None:
                best = d if best is None else min(best, d)
    return best


def validate_cron_expr(expr: str) -> Dict[str, Any]:
    """返回 {ok, error?, min_interval?}。任一段非法即整体拒绝（不假调度）。"""
    if not (expr or "").strip():
        return {"ok": False, "error": "cron_expr 为空"}
    for sub in expr.split("|"):
        if len(sub.strip().split()) != 5:
            return {"ok": False, "error": f"cron 段数错误（需5段）: {sub.strip()!r}"}
        if not parse_cron_fields(sub):
            return {"ok": False, "error": f"cron 字段无法解析（越界/反序/非法值）: {sub.strip()!r}"}
    mi = min_interval_minutes(expr)
    if mi is not None and mi < MIN_INTERVAL_MINUTES:
        return {"ok": False, "error": f"调度过密（最小间隔 {mi} 分钟 < {MIN_INTERVAL_MINUTES}）",
                "min_interval": mi}
    return {"ok": True, "min_interval": mi}


def validate_job_count(current_count: int, limit: int = MAX_JOBS_PER_USER) -> Dict[str, Any]:
    if current_count >= limit:
        return {"ok": False, "error": f"定时任务数已达上限 {limit}"}
    return {"ok": True}


def guard_create(*, cron_expr: str = "", existing_count: int = 0) -> Dict[str, Any]:
    """create_job 统一入口闸（REST / Agent 工具共用，fail-closed）。"""
    v = validate_cron_expr(cron_expr) if cron_expr else {"ok": True, "min_interval": None}
    if not v.get("ok"):
        return v
    c = validate_job_count(existing_count)
    if not c.get("ok"):
        return c
    return {"ok": True, "min_interval": v.get("min_interval")}
