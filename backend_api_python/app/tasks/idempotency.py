# -*- coding: utf-8 -*-
"""idempotency.py — 动作幂等层（契约 G / 设计 §13.5#14）：action_key 设计 + qd_action_idem 状态机。

作用：动作「恰好执行一次」的资金安全边界。claim（认领）→ 执行 → mark（落账）三段式；
     恢复/补跑先查 qd_action_idem，已落地不重放；trade 类 at-most-once，绝不自动重放。
来源：OpenClaw assistant / 多形态任务调度-后端C（动作层+风控横切层+幂等）/ 2026-11-28

关键设计 / 坑点：
  · action_key = f"{run_id}:{idx}"（契约 G 冻结）；trade 另有 client_order_id =
    f"qd-{job_id}-{run_id}-{idx}"（契约 G / §13.5#14，贯穿到挂单层防双发）。
    ⚠ **补跑/恢复必须携带原 run_id**（重执行原 run 行）——若补跑生成新 run_id，幂等键漂移，
    「已落地不重放」防线即失效（trade 还剩 client_order_id 在挂单层兜底）。
  · 状态机（恢复策略，契约 G / 任务 #7）：
        (absent) --claim--> pending --成功--> done（终态，永不重放）
                                    |--语义失败(数据类)--> failed --重放--> pending（可再试）
                                    |--失败/异常(trade)--> needs_manual（终态，转人工）
      pending=在途/未决：未过期不重入；过期后**数据类**可接管重试，**trade 一律转人工**
      （在途超时=上一次执行半途死掉，trade 可能已发单，宁可人工核对不自动重发）。
  · done / needs_manual 是终态：mark_* 幂等且**不降级**（防止后到的 mark_failed 把
    needs_manual 覆盖成可重试——资金安全事故路径）。
  · claim **同进程可重入**（_active_claims）：actions/base.py 的统一包装与 trade 自身的
    「调用前查重」共用同一次认领生命周期，嵌套认领不再二次插入；跨进程仍靠
    INSERT ... ON CONFLICT DO NOTHING 原子互斥。
  · DB 注入点：set_db_exec(exec_fn)，exec_fn(sql, params=()) -> rows（SELECT/RETURNING
    返回行序列，写语句返回空）。**qd_risk_state 与本表共用同一注入**（risk.py 复用）。
    无 DB 时内存降级（进程内、重启即丢）——测试用；生产必须注入 PG 实现，否则 §13.2#6
    「重启不丢额度」不成立。
  · created_at 语义：每次认领/接管**刷新** created_at=NOW()，它是「本次尝试起点」，
    用于在途超时判定（SQL 走 UPDATE ... SET created_at = NOW()）。
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

__all__ = [
    "IdemClaim", "ST_PENDING", "ST_DONE", "ST_FAILED", "ST_NEEDS_MANUAL",
    "set_db_exec", "get_db_exec", "resolve_run_id", "make_action_key",
    "make_client_order_id", "peek", "claim", "mark_done", "mark_failed",
    "mark_needs_manual", "get_action_state", "reset_action", "reset_state",
    "DEFAULT_PENDING_STALE_SEC",
]

# ═══════════════════════════════════════════════════════════════
#  状态常量与分类
# ═══════════════════════════════════════════════════════════════

ST_PENDING = "pending"
ST_DONE = "done"
ST_FAILED = "failed"
ST_NEEDS_MANUAL = "needs_manual"

#: trade 动作类型名（at-most-once 特判的唯一分类依据）
TRADE = "trade"
#: 数据类动作（alert / agent_prompt / function）：可指数退避重试、恢复可重放
DATA_ACTIONS = frozenset({"alert", "agent_prompt", "function"})

#: 在途（pending）超时阈值：超时后数据类可接管重试、trade 转人工
DEFAULT_PENDING_STALE_SEC = 3600


# ═══════════════════════════════════════════════════════════════
#  DB 注入（qd_action_idem 与 qd_risk_state 共用一个执行器）
# ═══════════════════════════════════════════════════════════════

_db_exec: Optional[Callable[..., Sequence[Sequence[Any]]]] = None
_db_lock = threading.RLock()

# 内存降级：{action_key: {"status", "run_id", "created_at"}}
_mem_rows: Dict[str, Dict[str, Any]] = {}
# 同进程在途认领集合（重入检测）
_active_claims: set = set()


def set_db_exec(exec_fn: Callable[..., Sequence[Sequence[Any]]]) -> None:
    """注入 DB 执行器（启动期一次）。

    约定签名：exec_fn(sql: str, params: Sequence[Any] = ()) -> Sequence[Sequence[Any]]
    · SELECT / INSERT ... RETURNING → 返回行序列（tuple 行）
    · 普通写语句 → 返回空序列
    · 占位符统一 %s（psycopg2 口径），由注入方负责适配/提交/异常。
    """
    global _db_exec
    _db_exec = exec_fn


def get_db_exec() -> Optional[Callable[..., Sequence[Sequence[Any]]]]:
    return _db_exec


def reset_state() -> None:
    """清空内存态与在途认领（测试/管理用；不影响已注入的 db 执行器）。"""
    with _db_lock:
        _mem_rows.clear()
        _active_claims.clear()


# ═══════════════════════════════════════════════════════════════
#  键设计（契约 G / §13.5#14）
# ═══════════════════════════════════════════════════════════════

def resolve_run_id(ctx: Any = None, action: Optional[Dict[str, Any]] = None,
                   required: bool = True) -> Optional[int]:
    """解析 run_id：action['run_id'] / action['_run_id'] / ctx.eval_snapshot['run_id']。

    缺失即抛 ValueError（不猜）：幂等键与预算计费去重都依赖 run_id，静默降级会造成
    双发或双计。集成契约：worker 在调动作层前必须把 run_id 放进 action 映射或
    eval_snapshot（见报告「注入点清单」）。
    """
    candidates = []
    if action:
        candidates.append(action.get("run_id"))
        candidates.append(action.get("_run_id"))
    if ctx is not None:
        snap = getattr(ctx, "eval_snapshot", None) or {}
        candidates.append(snap.get("run_id"))
    for cand in candidates:
        if cand is not None and str(cand).strip() != "":
            try:
                return int(cand)
            except (TypeError, ValueError):
                raise ValueError(f"run_id 不是整数: {cand!r}") from None
    if required:
        raise ValueError(
            "缺 run_id：worker 必须在 action['run_id'] 或 ctx.eval_snapshot['run_id'] 提供"
            "（action_key/幂等与预算计费去重依赖它，不猜）"
        )
    return None


def make_action_key(run_id: Any, idx: int) -> str:
    """action_key = f"{run_id}:{idx}"（契约 G 冻结格式）。"""
    return f"{run_id}:{idx}"


def make_client_order_id(job_id: Any, run_id: Any, idx: int) -> str:
    """client_order_id = f"qd-{job_id}-{run_id}-{idx}"（契约 G / §13.5#14）。"""
    return f"qd-{job_id}-{run_id}-{idx}"


# ═══════════════════════════════════════════════════════════════
#  qd_action_idem 读写封装
# ═══════════════════════════════════════════════════════════════

_SQL_INSERT = (
    "INSERT INTO qd_action_idem (action_key, run_id, status, created_at) "
    "VALUES (%s, %s, %s, NOW()) ON CONFLICT (action_key) DO NOTHING RETURNING action_key"
)
_SQL_GET = "SELECT status, run_id, created_at FROM qd_action_idem WHERE action_key = %s"
_SQL_UPDATE = "UPDATE qd_action_idem SET status = %s WHERE action_key = %s"
_SQL_UPDATE_REFRESH = "UPDATE qd_action_idem SET status = %s, created_at = NOW() WHERE action_key = %s"
_SQL_DELETE = "DELETE FROM qd_action_idem WHERE action_key = %s"
_SQL_LIST = "SELECT action_key, status, run_id, created_at FROM qd_action_idem WHERE action_key LIKE %s ORDER BY created_at"


@dataclass(frozen=True)
class IdemClaim:
    """claim 判定结果。"""
    claimed: bool
    status: str = ST_PENDING       # 归一后的当前状态（absent→pending）
    reason: str = ""
    reentrant: bool = False        # 同进程嵌套重入认领


def _now() -> datetime:
    return datetime.now()


def _age_sec(created_at: Any) -> float:
    """created_at 兼容 datetime / ISO 字符串（psycopg2/内存两态）。"""
    if created_at is None:
        return 0.0
    if isinstance(created_at, str):
        try:
            created_at = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
    try:
        return max(0.0, (_now() - created_at.replace(tzinfo=None)).total_seconds())
    except Exception:  # noqa: BLE001 — 年龄算不出按 0（不猜新旧，按在途处理）
        return 0.0


def _insert_pending(key: str, run_id: Any) -> bool:
    """原子插入 pending；返回 False=已被占用（ON CONFLICT DO NOTHING）。"""
    ex = get_db_exec()
    if ex is not None:
        rows = ex(_SQL_INSERT, (key, run_id, ST_PENDING))
        return bool(rows)
    with _db_lock:
        if key in _mem_rows:
            return False
        _mem_rows[key] = {"status": ST_PENDING, "run_id": run_id, "created_at": _now()}
        return True


def _get_row(key: str) -> Optional[Dict[str, Any]]:
    ex = get_db_exec()
    if ex is not None:
        rows = ex(_SQL_GET, (key,))
        if not rows:
            return None
        status, run_id, created_at = rows[0][:3]
        return {"status": status, "run_id": run_id, "created_at": created_at}
    with _db_lock:
        row = _mem_rows.get(key)
        return dict(row) if row else None


def _set_status(key: str, status: str, refresh_created: bool = False) -> None:
    ex = get_db_exec()
    if ex is not None:
        sql = _SQL_UPDATE_REFRESH if refresh_created else _SQL_UPDATE
        ex(sql, (status, key))
        return
    with _db_lock:
        row = _mem_rows.get(key)
        if row is None:
            _mem_rows[key] = {"status": status, "run_id": None, "created_at": _now()}
        else:
            row["status"] = status
            if refresh_created:
                row["created_at"] = _now()


# ═══════════════════════════════════════════════════════════════
#  状态机操作（claim / mark_*）
# ═══════════════════════════════════════════════════════════════

def peek(action_key: str) -> Optional[Dict[str, Any]]:
    """只读查记录（trade「调用前查 qd_action_idem 已落地不重放」用，无副作用）。"""
    return _get_row(str(action_key))


def claim(action_key: str, run_id: Any, action_type: str,
          pending_stale_sec: int = DEFAULT_PENDING_STALE_SEC) -> IdemClaim:
    """认领动作执行权（幂等前置查重，契约 G）。

    决策表见模块 docstring 状态机。is_trade 判定按 action_type（记录里不存类型——
    同一 action_key 永远对应同一动作，调用方自带类型足够）。
    """
    key = str(action_key)
    is_trade = (action_type == TRADE)
    with _db_lock:
        # 同进程重入：base 包装器 + trade 自查共用同一次生命周期
        if key in _active_claims:
            return IdemClaim(True, ST_PENDING, "重入认领（同进程嵌套执行）", reentrant=True)

        row = _get_row(key)
        if row is None:
            if not _insert_pending(key, run_id):
                return IdemClaim(False, ST_PENDING, "并发认领冲突（他处在途）")
            _active_claims.add(key)
            return IdemClaim(True, ST_PENDING, "认领成功")

        status = row.get("status")
        if status == ST_DONE:
            return IdemClaim(False, ST_DONE, "已落地（done），幂等不重放")
        if status == ST_NEEDS_MANUAL:
            return IdemClaim(False, ST_NEEDS_MANUAL, "需人工处理，不重放")

        if status == ST_FAILED:
            if is_trade:
                # 防御性升级：trade 的 failed 也不重放（契约：宁可漏单不双单）
                _set_status(key, ST_NEEDS_MANUAL)
                return IdemClaim(False, ST_NEEDS_MANUAL, "trade 失败不重放，升级人工处理")
            _set_status(key, ST_PENDING, refresh_created=True)
            _active_claims.add(key)
            return IdemClaim(True, ST_PENDING, "数据类失败记录，恢复重试")

        # pending（在途/未决）
        age = _age_sec(row.get("created_at"))
        if age < pending_stale_sec:
            return IdemClaim(False, ST_PENDING, f"在途 {age:.0f}s（<{pending_stale_sec}s），不重入")
        if is_trade:
            _set_status(key, ST_NEEDS_MANUAL)
            return IdemClaim(False, ST_NEEDS_MANUAL,
                             f"trade 在途超时未决（{age:.0f}s），转人工（at-most-once）")
        _set_status(key, ST_PENDING, refresh_created=True)
        _active_claims.add(key)
        return IdemClaim(True, ST_PENDING, f"在途超时 {age:.0f}s，数据类接管重试")


def _mark_terminal(key: str, status: str, detail: str = "") -> bool:
    """终态落账。done/needs_manual 不降级；返回是否发生状态变化（供日志）。"""
    key = str(key)
    with _db_lock:
        row = _get_row(key)
        cur = row.get("status") if row else None
        if cur == ST_DONE or cur == ST_NEEDS_MANUAL:
            # 终态保护：不覆盖（防 needs_manual→failed 降级这类资金事故路径）
            logger.debug("[Idem] %s 已终态 %s，忽略 mark_%s（%s）", key, cur, status, detail)
            _active_claims.discard(key)
            return False
        if row is None:
            _set_status(key, status)
        elif cur != status:
            _set_status(key, status)
        _active_claims.discard(key)
        return cur != status


def mark_done(action_key: str, detail: str = "") -> bool:
    """执行成功落账（终态：永不重放）。"""
    return _mark_terminal(action_key, ST_DONE, detail)


def mark_failed(action_key: str, detail: str = "") -> bool:
    """失败落账。数据类=可重试；trade 侧由 claim 重放时防御性升级为 needs_manual。"""
    return _mark_terminal(action_key, ST_FAILED, detail)


def mark_needs_manual(action_key: str, detail: str = "") -> bool:
    """trade 失败/异常落人工处理（终态：不重放）。"""
    return _mark_terminal(action_key, ST_NEEDS_MANUAL, detail)


# ═══════════════════════════════════════════════════════════════
#  admin 查询 / 重置
# ═══════════════════════════════════════════════════════════════

def get_action_state(action_key: str) -> Optional[Dict[str, Any]]:
    """admin：查单条幂等记录。"""
    row = _get_row(str(action_key))
    if row is not None:
        ca = row.get("created_at")
        row["created_at"] = ca.isoformat() if hasattr(ca, "isoformat") else ca
    return row


def list_action_states(prefix: str = "") -> List[Dict[str, Any]]:
    """admin：按 action_key 前缀列记录。"""
    ex = get_db_exec()
    like = f"{prefix}%"
    out: List[Dict[str, Any]] = []
    if ex is not None:
        for key, status, run_id, created_at in ex(_SQL_LIST, (like,)):
            out.append({"action_key": key, "status": status, "run_id": run_id,
                        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at})
        return out
    with _db_lock:
        for key in sorted(_mem_rows):
            if key.startswith(prefix):
                row = _mem_rows[key]
                ca = row.get("created_at")
                out.append({"action_key": key, "status": row["status"], "run_id": row.get("run_id"),
                            "created_at": ca.isoformat() if hasattr(ca, "isoformat") else ca})
    return out


def reset_action(action_key: str) -> None:
    """admin：删除幂等记录（人工核对「确未落地」后放行重试的唯一入口）。

    ⚠ 破坏幂等边界，只允许人工审计后调用；trade 重试会换新 client_order_id 前先删此记录。
    """
    key = str(action_key)
    ex = get_db_exec()
    if ex is not None:
        ex(_SQL_DELETE, (key,))
    else:
        with _db_lock:
            _mem_rows.pop(key, None)
    with _db_lock:
        _active_claims.discard(key)
