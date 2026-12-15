# -*- coding: utf-8 -*-
"""
worker.py — 多形态任务调度执行机（自 app/agent/cron/cron_worker.py 迁入 + 修缺陷）

作用：claim 互斥 / 超时 / 并发预算 / catch-up / runs 记录 / 交易日闸 / SSE 的
     统一执行包装器 + 契约 G 执行管线 + APScheduler DateTrigger 链式武装。
     存储面：qd_jobs / qd_job_runs（契约 D；旧表 qd_agent_cron_jobs 由
     app/tasks/migrations/ 的搬迁脚本一次性迁移，dev 阶段可重建）。

执行管线（契约 G，顺序固定）：
  claim → 数据质量闸(get_data_quality_gate，可空) → 条件求值(get_condition_eval
  /内置 alert_eval) → confirm 态判定（预警态仅 alert）→ edge/level 语义 →
  风控闸(get_risk_gate，仅 trade) → 动作分发(get_action_adapter/内置) →
  one_shot 命中消费

关键设计 / 坑点（编号见 cron模块缺陷审计_20261128.md，★=本次修复）：
  ★ H1 「命中才消费」：one_shot **带条件**的任务 claim 只加锁、命中后走
    `_consume_one_shot`（DELETE … WHERE id AND run_token，凭 token 原子消费，
    不再复用 claim 通路造成"锁在手 DELETE 永不可达"）。one_shot **无条件**的
    任务仍 claim 即 DELETE（至多一次）。
  ★ H1 补充语义（设计 §13.1#1 edge/level）：条件命中后置 **fired 位**
    （qd_jobs.last_fire_at 复用为触发态位）；edge=条件复位（求值 FALSE）才清除、
    期间不再重复推送；level=按 remind_interval_sec 重复。持久化在行上（重启/
    多进程不丢，claim 串行化写入）。
  ★ H2 告警错误路径记账：outcome["ok"] 只在真正完成时置 True（含"判定未命中
    正常返回"）；求值失败/推送未注入/推送异常一律 ok=False 走 error 记账。
  ★ M3 schema 迁移循环：每条 DDL 独立 commit、失败立即 rollback 再继续；
    有失败不置 _schema_ensured（下轮重试），不再出现"一条失败整批静默回滚"。
  ★ M4 reconcile 竞态：撤武装前校验「快照之后没有被并发 _arm_job 重写过」
    （_arm_stamps 版本戳 > baseline ⇒ 跳过清理），新任务不再被误撤武装。
  ★ L1 _publish 补救路径捕全 queue.Full，不再穿透中断执行流。
  ★ L2 并发额度释放在执行线程 finally（超时只记账不放额度），僵尸线程不再
    使 MAX_CONCURRENT_RUNS 预算失真。
  ★ L4 监听 EVENT_JOB_MAX_INSTANCES，被跳过的触发落账（不再静默丢）。
  · L3 已知残余风险（有意保留）：claim TTL = timeout + 300s margin；卡死超过
    TTL 后他进程可 re-claim 同一任务，与未死旧线程短暂双跑。靠 300s margin +
    动作幂等（契约 G/C 的 qd_action_idem）兜底；注释如实描述，不过度承诺。
  · 游标行形态：app.utils.db 的游标固定 RealDictCursor ⇒ fetchone() 返回 dict，
    必须按列名取值（row[0] 会 KeyError: 0）；裸 psycopg2 游标才是 tuple 行，两类
    游标不可混用同一套取值代码（本模块的 runs 落账按列名取 id）。
  · 依赖铁律：本模块不 import app.agent / app.services——agent_prompt/告警推送/
    trace 走 components.py 启动期注入；function 任务按 DB 里存的函数路径**动态
    加载**（热插拔，契约 A 口径）。
  · trigger_spec 时间型（cron/interval/once）由本模块武装；行情/形态/事件/agent
    型走 components 注册的 TriggerAdapter（B/编排者），未注入时留待对账循环
    自动武装，不报错不假调度。

来源：OpenClaw assistant / 后端A·多形态任务调度 P0 / 2026-11-28
（迁自 app/agent/cron/cron_worker.py，原作者 cron 重实现 2026-10-19 一系；
 旧文件保留为 re-export 薄壳，见 app/agent/cron/）
"""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time as _time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import components
from . import scheduler as _sched
from .types import (
    DataQuality,
    EvalResult,
    Job,
    TickContext,
    TriggerContext,
    TriggerMode,
    TriggerSource,
    ActionResult,
)

logger = logging.getLogger(__name__)

TZ_CN = timezone(timedelta(hours=8))

# ═══════════════════════════════════════════════════════════════
#  配置
# ═══════════════════════════════════════════════════════════════

#: claim TTL = timeout_seconds + margin（附录 A7-1：防执行未完被他进程 re-claim 双跑）
CLAIM_MARGIN_SECONDS = int(os.getenv("QD_CRON_CLAIM_MARGIN", "300"))
#: 并发预算（附录 C1-15）：同时执行的任务上限，超出排队并记录等待时长
MAX_CONCURRENT_RUNS = int(os.getenv("QD_CRON_MAX_CONCURRENT", "3"))
#: 对账周期（秒）（附录 B1-2：多 worker CRUD 传播）
RECONCILE_SECONDS = int(os.getenv("QD_CRON_RECONCILE_SECONDS", "45"))
#: runs 表保留天数（附录 B3-11）
RUNS_KEEP_DAYS = int(os.getenv("QD_CRON_RUNS_KEEP_DAYS", "30"))

_run_slots = threading.BoundedSemaphore(MAX_CONCURRENT_RUNS)


def claim_ttl_seconds(timeout_seconds: int) -> int:
    """claim 持有时长 = 执行超时 + margin。"""
    return int(timeout_seconds or 300) + CLAIM_MARGIN_SECONDS


# ═══════════════════════════════════════════════════════════════
#  SSE 事件总线（已知限制见文件头：跨进程事实源是 qd_job_runs 表）
# ═══════════════════════════════════════════════════════════════

_subscribers: List[queue.Queue] = []
_subscribers_lock = threading.Lock()


def subscribe() -> queue.Queue:
    q = queue.Queue(maxsize=256)
    with _subscribers_lock:
        _subscribers.append(q)
    return q


def unsubscribe(q: queue.Queue):
    with _subscribers_lock:
        try:
            _subscribers.remove(q)
        except ValueError:
            pass


def _publish(event: dict):
    """SSE 广播。★ L1：补救路径内层 put_nowait 也捕全（满队列竞争 queue.Full
    不得穿透中断执行流——claim 已持有时异常会让锁滞留到 TTL）。"""
    with _subscribers_lock:
        subs = list(_subscribers)
    for q in subs:
        try:
            q.put_nowait(event)
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(event)
            except Exception:              # noqa: BLE001 — 丢弃该订阅者本条即可
                pass
        except Exception:                  # noqa: BLE001 — 广播失败不阻断执行
            pass


def _make_event(event_type: str, job_id: int, job_name: str, **extra) -> dict:
    ev = {
        "type": event_type,
        "job_id": job_id,
        "job_name": job_name,
        "timestamp": datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S"),
    }
    ev.update(extra)
    return ev


# ═══════════════════════════════════════════════════════════════
#  触发时刻推导（唯一推导入口；DB 的 next_run 列仅展示）
# ═══════════════════════════════════════════════════════════════


def next_cron_time(cron_expr: str, after: datetime,
                   max_search_days: int = 62) -> Optional[datetime]:
    """计算 `after` 之后的下一触发时刻。支持 | 多段，取最早。

    Returns:
        下一个匹配时刻；**表达式非法或窗口内无匹配时返回 None**（绝不假调度）。
    """
    return _sched.next_fire_time(cron_expr, after, max_search_days=max_search_days)


def _spec_of(job: dict) -> dict:
    """行 → trigger_spec dict（兼容迁移期两种形态：JSONB / 旧 cron_expr 列）。"""
    spec = job.get("trigger_spec")
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except Exception:                  # noqa: BLE001
            spec = {}
    spec = dict(spec or {})
    if not spec.get("type"):
        spec["type"] = "cron" if (spec.get("cron") or job.get("cron_expr")) else spec.get("type")
    if not spec.get("cron") and job.get("cron_expr"):
        spec.setdefault("cron", job.get("cron_expr"))
    # 契约 D：trigger_mode/remind_interval_sec/confirm/priority 以列为准（可查询），
    # trigger_spec 内的同名键为创建时快照；列存在则覆盖。
    if job.get("trigger_mode"):
        spec["trigger_mode"] = job.get("trigger_mode")
    if job.get("remind_interval_sec") is not None:
        spec["remind_interval_sec"] = job.get("remind_interval_sec")
    if job.get("confirm_mode"):
        spec["confirm"] = job.get("confirm_mode")
    if job.get("priority") is not None:
        spec["priority"] = job.get("priority")
    return spec


def _next_run_time(row: dict, after: datetime,
                   max_search_days: int = 400) -> Optional[datetime]:
    """按 trigger_spec 形态推导下次触发时刻；非时间型返回 None（由适配器驱动）。"""
    spec = _spec_of(row)
    ttype = str(spec.get("type") or "cron")
    if ttype == "cron":
        return next_cron_time(spec.get("cron") or "", after, max_search_days=max_search_days)
    if ttype == "once":
        from .registry import parse_at_datetime       # 延迟导入避免环
        at = parse_at_datetime(spec.get("at"))
        if at and at > after:
            return at
        return None
    if ttype == "interval":
        try:
            sec = int(spec.get("interval_sec") or 0)
        except (TypeError, ValueError):
            return None
        return after + timedelta(seconds=sec) if sec > 0 else None
    return None            # price/indicator/agent/event：数据/事件驱动，无时间武装


# ═══════════════════════════════════════════════════════════════
#  Schema 双路迁移（docker 首启 SQL + 启动幂等 ensure）
#  ⚠ 与 app/tasks/migrations/qd_jobs_v1_20261128.sql 同源，改动须两处同步
# ═══════════════════════════════════════════════════════════════

_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS qd_jobs (
        id BIGSERIAL PRIMARY KEY,
        name TEXT NOT NULL,
        user_id BIGINT,
        owner_kind TEXT NOT NULL DEFAULT 'user',
        schema_version INT NOT NULL DEFAULT 1,
        trigger_spec JSONB NOT NULL,
        "condition" TEXT,
        actions JSONB NOT NULL,
        risk JSONB,
        trigger_mode TEXT NOT NULL DEFAULT 'edge',
        remind_interval_sec INT,
        confirm_mode TEXT NOT NULL DEFAULT 'bar_close',
        priority INT NOT NULL DEFAULT 5,
        one_shot BOOLEAN NOT NULL DEFAULT FALSE,
        enabled BOOLEAN NOT NULL DEFAULT TRUE,
        max_fires_per_day INT,
        cooldown_sec INT NOT NULL DEFAULT 0,
        fail_streak INT NOT NULL DEFAULT 0,
        last_fire_at TIMESTAMPTZ,
        next_run TIMESTAMPTZ,
        -- 执行机运营列（契约 D 补充；claim/超时/展示所需）：
        description TEXT,
        session_id VARCHAR(128),
        misfire_grace_time INTEGER,
        trading_days_only BOOLEAN NOT NULL DEFAULT FALSE,
        timeout_seconds INTEGER NOT NULL DEFAULT 300,
        locked_until TIMESTAMPTZ,
        run_token VARCHAR(64),
        last_run_at TIMESTAMPTZ,
        last_success_at TIMESTAMPTZ,
        last_error TEXT,
        error_count INT NOT NULL DEFAULT 0,
        total_runs INT NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    """CREATE TABLE IF NOT EXISTS qd_job_runs (
        id BIGSERIAL PRIMARY KEY,
        job_id BIGINT,
        job_name TEXT,
        trigger_source VARCHAR(24) NOT NULL DEFAULT 'cron',
        status VARCHAR(24) NOT NULL,
        is_misfire BOOLEAN NOT NULL DEFAULT FALSE,
        data_quality VARCHAR(16),
        eval_trace JSONB,
        action_results JSONB,
        fire_time TIMESTAMPTZ,
        started_at TIMESTAMPTZ,
        finished_at TIMESTAMPTZ,
        queue_wait_seconds REAL,
        duration_seconds REAL,
        output_preview TEXT,
        error TEXT,
        claimed_by TEXT,
        claim_token VARCHAR(64)
    )""",
    """CREATE TABLE IF NOT EXISTS qd_risk_state (
        key TEXT PRIMARY KEY,
        value JSONB,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    """CREATE TABLE IF NOT EXISTS qd_action_idem (
        action_key TEXT PRIMARY KEY,
        run_id BIGINT,
        status TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_qd_jobs_enabled ON qd_jobs(enabled, id)",
    "CREATE INDEX IF NOT EXISTS idx_qd_job_runs_job ON qd_job_runs(job_id, started_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_qd_job_runs_started ON qd_job_runs(started_at DESC)",
)

_schema_ensured = False


def _ensure_task_schema():
    """存量库幂等建表（fail-open：单条失败只告警，不让启动崩）。

    ★ M3：每条语句**独立事务**（execute 后立即 commit；失败先 rollback 再继续）——
    旧实现在同一事务里跑完全部 DDL，一条失败 ⇒ PG 事务 aborted ⇒ 后续全废且
    末尾 commit 等价整体回滚，再置 _schema_ensured=True 终身不重试。
    现在：有任一失败则**不置** ensured 标记，下次调用重试。
    """
    global _schema_ensured
    if _schema_ensured:
        return
    failed = 0
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            for stmt in _SCHEMA_STATEMENTS:
                try:
                    cur.execute(stmt)
                    conn.commit()
                except Exception as e:                      # noqa: BLE001
                    failed += 1
                    try:
                        conn.rollback()                     # ★ M3：失败立即回滚本条
                    except Exception:                       # noqa: BLE001
                        pass
                    logger.warning("[TaskWorker] schema 语句失败(跳过): %s — %s",
                                   stmt.splitlines()[0][:80], e)
        if failed:
            logger.error("[TaskWorker] schema ensure 有 %d 条失败，不标记完成（下次启动重试）",
                         failed)
            return
        _schema_ensured = True
        logger.info("[TaskWorker] schema ensure 完成（%d 条语句）", len(_SCHEMA_STATEMENTS))
    except Exception as e:                                  # noqa: BLE001
        logger.error("[TaskWorker] schema ensure 失败: %s", e)


# ═══════════════════════════════════════════════════════════════
#  DB 小工具
# ═══════════════════════════════════════════════════════════════

# condition/actions/trigger_spec 为 JSONB/TEXT（契约 D）；旧行的 mode/prompt 等
# 由迁移脚本翻译成 actions，_actions_of 兼容读两种形态。
_JOB_COLUMNS = ("id, name, user_id, owner_kind, schema_version, trigger_spec, "
                '"condition", actions, risk, trigger_mode, remind_interval_sec, '
                "confirm_mode, priority, one_shot, enabled, max_fires_per_day, "
                "cooldown_sec, fail_streak, last_fire_at, next_run, description, "
                "session_id, misfire_grace_time, trading_days_only, timeout_seconds, "
                "locked_until, run_token, last_run_at, last_success_at, last_error, "
                "error_count, total_runs, created_at, updated_at")


def _as_aware(dt):
    """naive → 本时区补正（B3-13：TIMESTAMPTZ 正常返回 aware，防御性兜底比较不抛）。"""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_CN)
    return dt


def _as_obj(v):
    """JSONB 列可能被驱动返回为 str（假连接/不同 cursor 配置）→ 统一转对象。"""
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:                                  # noqa: BLE001
            return {}
    return v


def _load_job_row(job_id: int) -> Optional[dict]:
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT {_JOB_COLUMNS} FROM qd_jobs WHERE id = %s", (job_id,))
            row = cur.fetchone()
        return dict(row) if row else None
    except Exception as e:                                  # noqa: BLE001
        logger.error("[TaskWorker] 读取任务 %s 失败: %s", job_id, e)
        return None


def _load_enabled_jobs() -> List[dict]:
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT {_JOB_COLUMNS} FROM qd_jobs WHERE enabled = TRUE ORDER BY id")
            rows = cur.fetchall()
        return [dict(r) for r in rows]
    except Exception as e:                                  # noqa: BLE001
        logger.error("[TaskWorker] 读取 enabled 任务失败: %s", e)
        return []


def _json_dumps(v):
    if v is None or isinstance(v, str):
        return v
    try:
        return json.dumps(v, ensure_ascii=False, default=str)
    except Exception:                                      # noqa: BLE001
        return None


def _record_run(*, job_id, job_name, status: str, trigger_source: str = "cron",
                fire_time=None, started_at=None, finished_at=None,
                is_misfire: bool = False, queue_wait=None, duration=None,
                output_preview: str = "", error: str = "",
                data_quality=None, eval_trace=None, action_results=None,
                claim_token: str = "") -> Optional[int]:
    """运行历史落账（附录 A2-5：cron 层证据链，含 skipped/missed/blocked）。

    Returns:
        插入行的 run_id（lastrowid）；失败时 None。worker 用它注入 action 幂等键。
    """
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO qd_job_runs
                    (job_id, job_name, trigger_source, fire_time, started_at,
                     finished_at, status, is_misfire, queue_wait_seconds,
                     duration_seconds, output_preview, error,
                     data_quality, eval_trace, action_results, claimed_by, claim_token)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING id
            """, (job_id, job_name, trigger_source, fire_time,
                  started_at or datetime.now(TZ_CN),
                  finished_at or datetime.now(TZ_CN), status, is_misfire,
                  round(queue_wait, 3) if queue_wait is not None else None,
                  round(duration, 3) if duration is not None else None,
                  (output_preview or "")[:500], (error or "")[:1000],
                  data_quality.value if isinstance(data_quality, DataQuality) else data_quality,
                  _json_dumps(eval_trace), _json_dumps(action_results),
                  _CLAIMED_BY, claim_token or None))
            row = cur.fetchone()
            conn.commit()
            # 游标行是 dict（app.utils.db 固定 RealDictCursor）→ 按列名取 id；
            # 勿用 row[0]（KeyError: 0 ⇒ run_id 丢失 ⇒ 动作层「缺 run_id」硬失败）
            return int(row["id"] if isinstance(row, dict) else row[0]) if row else None
    except Exception as e:                                  # noqa: BLE001
        logger.error("[TaskWorker] runs 落账失败 job=%s: %s", job_id, e)
        return None


#: 本执行体标识（runs 表 claimed_by）
_CLAIMED_BY = f"{os.uname().nodename if hasattr(os, 'uname') else 'host'}:{os.getpid()}"


def _update_run_status(run_id: int, *, status: str, duration=None,
                       output_preview: str = "", error: str = "",
                       data_quality=None, eval_trace=None, action_results=None) -> bool:
    """更新预插 run 行的最终状态（替代重复 INSERT）。

    Returns:
        True=落账成功；False=落账失败（调用方应在 outcome 标记，不静默吞）。
    """
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                UPDATE qd_job_runs
                SET finished_at = NOW(), status = %s, duration_seconds = %s,
                    output_preview = %s, error = %s, data_quality = %s,
                    eval_trace = %s, action_results = %s
                WHERE id = %s
            """, (status,
                  round(duration, 3) if duration is not None else None,
                  (output_preview or "")[:500], (error or "")[:1000],
                  data_quality.value if isinstance(data_quality, DataQuality) else data_quality,
                  _json_dumps(eval_trace), _json_dumps(action_results),
                  run_id))
            conn.commit()
        return True
    except Exception as e:                                  # noqa: BLE001
        logger.exception("[TaskWorker] 更新 run 状态失败 run_id=%s: %s", run_id, e)
        return False


def _update_job_status(job_id: int, success: bool, error: str = ""):
    try:
        from app.utils.db import get_db_connection
        now = datetime.now(TZ_CN)
        with get_db_connection() as conn:
            cur = conn.cursor()
            if success:
                cur.execute("""
                    UPDATE qd_jobs
                    SET last_run_at = %s, last_success_at = %s, last_error = NULL,
                        error_count = 0, total_runs = total_runs + 1, updated_at = %s
                    WHERE id = %s
                """, (now, now, now, job_id))
            else:
                cur.execute("""
                    UPDATE qd_jobs
                    SET last_run_at = %s, last_error = %s,
                        error_count = error_count + 1, total_runs = total_runs + 1, updated_at = %s
                    WHERE id = %s
                """, (now, error[:1000], now, job_id))
            conn.commit()
    except Exception as e:                                  # noqa: BLE001
        logger.error("[TaskWorker] 更新任务状态失败 id=%s: %s", job_id, e)


def _disable_job(job_id: int, reason: str):
    """非法表达式 → 禁用 + 日志（附录 A7-3：不静默跳过、不让启动崩）。"""
    logger.error("[TaskWorker] 任务 %s 非法已禁用: %s", job_id, reason)
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                UPDATE qd_jobs
                SET enabled = FALSE, last_error = %s, updated_at = %s
                WHERE id = %s
            """, (f"[tasks] 表达式非法已禁用: {reason[:200]}", datetime.now(TZ_CN), job_id))
            conn.commit()
    except Exception as e:                                  # noqa: BLE001
        logger.error("[TaskWorker] 禁用任务 %s 失败: %s", job_id, e)


def _mark_fired(job_id: int):
    """置 fired 位/记录触发时间（edge/level 语义共用，见文件头 ★H1 补充语义）。"""
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE qd_jobs SET last_fire_at = %s, updated_at = %s WHERE id = %s",
                        (datetime.now(TZ_CN), datetime.now(TZ_CN), job_id))
            conn.commit()
    except Exception as e:                                  # noqa: BLE001
        logger.error("[TaskWorker] 置 fired 位失败 id=%s: %s", job_id, e)


def _reset_edge_state(job_id: int):
    """edge 复位：条件不再满足 ⇒ 清 fired 位，允许下次命中再触发（§13.1#1）。"""
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE qd_jobs SET last_fire_at = NULL, updated_at = %s "
                        "WHERE id = %s AND last_fire_at IS NOT NULL",
                        (datetime.now(TZ_CN), job_id))
            conn.commit()
    except Exception as e:                                  # noqa: BLE001
        logger.error("[TaskWorker] edge 复位失败 id=%s: %s", job_id, e)


# ═══════════════════════════════════════════════════════════════
#  claim 互斥（附录 A1-1 / B1-4 / A7-1）
#  · 无条件任务（含 one_shot）：UPDATE … RETURNING 原子抢执行权
#  · one_shot 无条件：DELETE … RETURNING 作原子 claim，天然至多一次
#  · one_shot 带条件（alert 类）：「命中才消费」——claim 只加锁，
#    命中后由管线走 _consume_one_shot 消费（★ H1：DELETE 凭 run_token，
#    不再复用 claim 通路 ⇒ 旧 bug「DELETE 永不可达、命中后永久重复推送」）
#  · 执行结束由执行线程释放（finally）；崩溃靠 TTL 自然恢复
# ═══════════════════════════════════════════════════════════════


def _actions_of(job: dict) -> List[dict]:
    """行 → 动作列表。迁移过渡：兼容旧 mode/prompt/function_path 构造（详见文件头）。"""
    acts = _as_obj(job.get("actions"))
    if isinstance(acts, list) and acts:
        return acts
    mode = job.get("mode")
    if mode == "alert":
        notify = _as_obj(job.get("notify")) or {}
        return [{"type": "alert", "channels": notify.get("channels") or ["browser"],
                 "targets": notify.get("targets") or {},
                 "user_id": notify.get("user_id") or 1}]
    if mode == "function":
        return [{"type": "function", "function_path": job.get("function_path")}]
    return [{"type": "agent_prompt", "prompt": job.get("prompt"),
             "session_id": job.get("session_id")}]


def _has_condition(job: dict) -> bool:
    """是否「命中才消费/需要条件求值」的任务。旧形态 mode='alert' 等价带条件。"""
    cond = job.get("condition")
    if isinstance(cond, str):
        cond = cond.strip()
    if cond:
        return True
    return job.get("mode") == "alert"


def _claim_job(job: dict) -> Optional[dict]:
    """抢执行权。成功返回**以 DB 为准**的完整任务行；失败 None。

    one_shot 的消费策略在**本函数内**分派（调用方零记忆）：
      · one_shot 且**不带条件**：claim 即 DELETE ... RETURNING（原子至多一次）。
      · one_shot 且**带条件**（alert 类）：只 UPDATE 加锁——**绝不 DELETE**，
        否则第一次检查未命中就把任务删了 ⇒ 永远等不到条件成立。命中后由
        执行管线调用 _consume_one_shot 完成消费（★ H1）。
    """
    job_id = job.get("id")
    if not job_id:
        return None
    token = uuid.uuid4().hex
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            if job.get("one_shot") and not _has_condition(job):
                # 原子 claim：拿到行的进程才有执行权（行即删除 ⇒ 至多一次）
                cur.execute("DELETE FROM qd_jobs WHERE id = %s AND enabled = TRUE RETURNING *",
                            (job_id,))
            else:
                ttl = claim_ttl_seconds(int(job.get("timeout_seconds") or 300))
                now = datetime.now(TZ_CN)
                cur.execute("""
                    UPDATE qd_jobs
                    SET locked_until = %s, run_token = %s
                    WHERE id = %s AND enabled = TRUE
                      AND (locked_until IS NULL OR locked_until < %s)
                    RETURNING *
                """, (now + timedelta(seconds=ttl), token, job_id, now))
            row = cur.fetchone()
            conn.commit()
        if not row:
            return None
        claimed = dict(row)
        claimed["__run_token"] = token
        return claimed
    except Exception as e:                                  # noqa: BLE001
        logger.error("[TaskWorker] claim 失败 job=%s: %s", job_id, e)
        return None


def _consume_one_shot(job: dict) -> bool:
    """★ H1 「命中才消费」的显式消费通路：DELETE … WHERE id AND run_token。

    凭 run_token 消费 ⇒ 只有当前 claim 持有者能删，防止误删他人执行中的任务。
    Returns:
        True=已消费；False=行已被他人动过/删除（如实记日志，不影响已推送）。
    """
    job_id = job.get("id")
    token = job.get("__run_token") or job.get("run_token") or ""
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM qd_jobs WHERE id = %s AND run_token = %s RETURNING id",
                        (job_id, token))
            row = cur.fetchone()
            conn.commit()
        if row:
            logger.info("[TaskWorker] 一次性任务已命中并消费: %s（id=%s）",
                        job.get("name"), job_id)
            return True
        logger.error("[TaskWorker] 一次性任务消费失败（行已变化）job=%s token=%s", job_id, token)
        return False
    except Exception as e:                                  # noqa: BLE001
        logger.error("[TaskWorker] 命中后删除任务失败 job=%s: %s", job_id, e)
        return False


def _release_claim(job_id: int, token: str):
    """执行线程自然结束时释放锁（超时不释放 ⇒ TTL 内任何时刻至多一个执行体）。"""
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                UPDATE qd_jobs
                SET locked_until = NULL, run_token = NULL
                WHERE id = %s AND run_token = %s
            """, (job_id, token))
            conn.commit()
    except Exception as e:                                  # noqa: BLE001
        logger.error("[TaskWorker] 释放 claim 失败 job=%s: %s", job_id, e)


# ═══════════════════════════════════════════════════════════════
#  交易日闸（附录 A1-4 / B2-9：fail-open + 日志，抄 market_cn/scheduler 先例）
# ═══════════════════════════════════════════════════════════════


def _is_trading_day_today() -> bool:
    try:
        from app.utils.trading_calendar import is_trading_day
        return bool(is_trading_day(datetime.now(TZ_CN).date()))
    except Exception as e:                                  # noqa: BLE001
        logger.warning("[TaskWorker] 交易日历不可用，fail-open 按交易日执行: %s", e)
        return True


# ═══════════════════════════════════════════════════════════════
#  条件求值 / edge-level 语义
# ═══════════════════════════════════════════════════════════════


def _to_job(row: dict) -> Job:
    """DB 行 → 契约 E 的 Job 数据结构。"""
    from .types import TriggerSpec
    spec_d = _spec_of(row)
    try:
        spec = TriggerSpec.from_dict(spec_d)
    except Exception as e:                                  # noqa: BLE001
        raise ValueError(f"trigger_spec 非法: {e}") from e
    return Job(
        id=int(row.get("id") or 0),
        name=str(row.get("name") or ""),
        trigger_spec=spec,
        actions=_actions_of(row),
        condition=row.get("condition"),
        risk=_as_obj(row.get("risk")),
        user_id=row.get("user_id"),
        owner_kind=str(row.get("owner_kind") or "user"),
        one_shot=bool(row.get("one_shot")),
        enabled=bool(row.get("enabled")),
        max_fires_per_day=row.get("max_fires_per_day"),
        cooldown_sec=int(row.get("cooldown_sec") or 0),
        fail_streak=int(row.get("fail_streak") or 0),
        last_fire_at=_as_aware(row.get("last_fire_at")),
    )


def _eval_condition(job: dict, ctx: TriggerContext) -> Tuple[EvalResult, dict, Optional[str], Optional[str]]:
    """条件求值（管线第 2 步）。

    Returns:
        (EvalResult, detail, error, err_kind)。err_kind ∈ {"undecidable", "error",
        None}：数据不足/陈旧/条件不可判定 ⇒ undecidable（不猜、不当 False）；
        结构非法/求值器异常/组件缺失 ⇒ error（★ H2：两种都绝不记 ok）。
    """
    cond = job.get("condition")
    if isinstance(cond, str):
        cond = cond.strip()
    if not cond:
        return EvalResult.TRUE, {}, None, None     # 无条件任务：到点即执行

    # 结构化单子句（legacy alert 条件）⇒ 内置确定性求值器（零 LLM 成本）
    cond_obj = cond
    if isinstance(cond, str):
        try:
            cond_obj = json.loads(cond)
        except Exception:                          # noqa: BLE001
            cond_obj = None
    if isinstance(cond_obj, dict) and cond_obj.get("symbol") and cond_obj.get("field"):
        from . import alert_eval
        res = alert_eval.evaluate(cond_obj)
        if res.get("error"):
            # 不可判定（数据缺失/陈旧/子句非法）：不猜、不当 False（★ H2 不记 ok）
            return EvalResult.UNDECIDABLE, res, f"告警条件无法判定: {res['error']}", "undecidable"
        return (EvalResult.TRUE if res.get("hit") else EvalResult.FALSE), res, None, None

    # 其他条件（表达式 DSL 等）⇒ B 工作流注入的求值器；缺失 fail-loud（不猜）
    evaluator = components.get_condition_eval()
    if evaluator is None:
        return EvalResult.UNDECIDABLE, {}, (
            "条件不是结构化单子句且未注入条件求值器"
            "（B 工作流需 components.register_condition_eval）"), "error"
    try:
        result = evaluator.evaluate(_to_job(job), ctx)
    except Exception as e:                          # noqa: BLE001
        return EvalResult.UNDECIDABLE, {}, f"条件求值异常: {type(e).__name__}: {e}", "error"
    if not isinstance(result, EvalResult):
        result = EvalResult(str(result))
    if result == EvalResult.UNDECIDABLE:
        return result, dict(ctx.eval_snapshot), None, "undecidable"
    return result, dict(ctx.eval_snapshot), None, None


def _edge_level_gate(job: dict) -> Tuple[bool, str]:
    """edge/level 触发语义（设计 §13.1#1，★ H1 顺带落地）。

    · edge（默认）：命中后置 fired 位（last_fire_at），条件复位（求值 FALSE）
      才清除；期间重复命中只记 skipped，不重复推送/不重复下单。
    · level：持续满足时按 remind_interval_sec 重复。
    状态持久化在行上（last_fire_at），跨进程/重启不丢（claim 串行化写入）。
    """
    spec = _spec_of(job)
    mode = str(spec.get("trigger_mode") or "edge")
    last = _as_aware(job.get("last_fire_at"))
    if mode == TriggerMode.LEVEL.value or mode == "level":
        try:
            remind = int(spec.get("remind_interval_sec") or 1800)
        except (TypeError, ValueError):
            remind = 1800
        if last is not None and (datetime.now(TZ_CN) - last).total_seconds() < remind:
            return False, f"level 冷却中（remind_interval={remind}s）"
        return True, ""
    # edge
    if last is not None:
        return False, "edge 已触发，待条件复位后再放行"
    return True, ""


# ═══════════════════════════════════════════════════════════════
#  内置动作实现（alert / agent_prompt / function）
#  能力不足的部分走 components 启动期注入（依赖铁律：不 import app.agent/services）
# ═══════════════════════════════════════════════════════════════


def _action_alert(job: dict, action: dict, ctx: TriggerContext,
                  detail: dict) -> ActionResult:
    """告警推送动作。★ H2：每条错误路径如实返回 ok=False，绝不记成功。"""
    name = job.get("name") or "告警"
    symbol = (detail or {}).get("symbol") or ""
    check = (detail or {}).get("check") or {}
    actual = (detail or {}).get("actual") or {}
    if check:
        detail_line = (f"{check.get('field')}={actual.get(check.get('field'))} "
                       f"{check.get('op')} {check.get('value')}")
    else:
        detail_line = str(job.get("condition") or "")
    title = f"告警触发：{name}"
    message = (f"{name}（{symbol}）条件满足\n{detail_line}\n"
               f"快照时间: {(detail or {}).get('snapshot_time') or '-'}")

    notifier = components.get_alert_notifier()
    if notifier is None:
        # fail-loud：命中却没人接 = 告警形同虚设，必须显式暴露
        err = "告警已命中但未注入推送实现（启动期需 components.register_alert_notifier）"
        logger.error("[TaskWorker] %s", err)
        return ActionResult(action_type="alert", ok=False, detail=err)
    channels = action.get("channels") or ["browser"]
    targets = action.get("targets") or {}
    user_id = int(action.get("user_id") or 1)
    try:
        result = notifier(user_id=user_id, title=title, message=message,
                          channels=channels, targets=targets,
                          symbol=symbol, alert_name=name)
    except Exception as e:                          # noqa: BLE001 — 如实记账
        return ActionResult(action_type="alert", ok=False,
                            detail=f"推送异常: {type(e).__name__}: {e}")
    return ActionResult(action_type="alert", ok=True,
                        detail="pushed", data={"notify_result": str(result)[:200]})


def _action_agent_prompt(job: dict, action: dict, ctx: TriggerContext) -> ActionResult:
    """agent_prompt 动作：把 prompt 交给 Agent 执行（处理器由 app 启动期注入）。"""
    handler = components.get_agent_prompt_handler()
    if handler is None:
        err = ("agent_prompt 动作未注入处理器（启动期需 "
               "components.register_agent_prompt_handler，勿静默跳过）")
        logger.error("[TaskWorker] %s", err)
        return ActionResult(action_type="agent_prompt", ok=False, detail=err)
    prompt = action.get("prompt") or job.get("prompt") or ""
    session_id = action.get("session_id") or job.get("session_id") or (
        "cron:" + str(job.get("id") or "default"))
    try:
        timeout = int(action.get("timeout_seconds") or job.get("timeout_seconds") or 300)
    except (TypeError, ValueError):
        timeout = 300
    try:
        result = handler(prompt, session_id=session_id, timeout=timeout)
        return ActionResult(action_type="agent_prompt", ok=True,
                            detail=str(result)[:200] if result is not None else "ok")
    except Exception as e:                          # noqa: BLE001
        return ActionResult(action_type="agent_prompt", ok=False,
                            detail=f"agent 执行异常: {type(e).__name__}: {e}")


def _action_function(job: dict, action: dict, ctx: TriggerContext) -> ActionResult:
    """function 动作：按 DB 存的函数路径动态加载执行（热插拔，契约 A 口径）。"""
    path = action.get("function_path") or job.get("function_path") or ""
    _trace(job, "run_start", trigger=str(ctx.source.value if ctx.source else "manual"))
    try:
        module_path, func_name = components.resolve_callable(path)
        import importlib
        fn = getattr(importlib.import_module(module_path), func_name)
        result = fn()
        _trace(job, "run_finish", status="ok")
        return ActionResult(action_type="function", ok=True,
                            detail=str(result)[:200] if result is not None else "ok")
    except Exception as e:                          # noqa: BLE001
        _trace(job, "run_finish", status="error")
        return ActionResult(action_type="function", ok=False,
                            detail=f"function 执行异常: {type(e).__name__}: {e}")


def _trace(job: dict, event: str, **fields):
    """trace 留痕（可选组件；未注入时 debug 日志，不影响执行）。"""
    emitter = components.get_trace_emitter()
    if emitter is None:
        logger.debug("[TaskWorker] trace(skip) %s job=%s %s", event, job.get("id"), fields)
        return
    try:
        emitter(event, job_id=job.get("id"), job_name=job.get("name"), **fields)
    except Exception as e:                          # noqa: BLE001
        logger.debug("[TaskWorker] trace 事件失败(忽略): %s", e)


def _dispatch_action(job: dict, action: dict, ctx: TriggerContext,
                     detail: dict, idx: int) -> ActionResult:
    """动作分发：components 注册的适配器优先，其次内置实现，缺失 fail-loud。"""
    atype = str(action.get("type") or "")
    adapter = components.get_action_adapter(atype)
    try:
        if adapter is not None:
            res = adapter.execute(ctx, action)
            return res if isinstance(res, ActionResult) else ActionResult(
                action_type=atype, ok=bool(res), detail=str(res)[:200])
        if atype == "alert":
            return _action_alert(job, action, ctx, detail)
        if atype in ("agent_prompt", "prompt"):
            return _action_agent_prompt(job, action, ctx)
        if atype == "function":
            return _action_function(job, action, ctx)
        return ActionResult(action_type=atype, ok=False,
                            detail=f"未知动作类型/无适配器: {atype!r}（fail-loud，不静默）")
    except Exception as e:                          # noqa: BLE001
        return ActionResult(action_type=atype or "unknown", ok=False,
                            detail=f"动作分发异常: {type(e).__name__}: {e}")


def _risk_check(job: dict, action: dict, ctx: TriggerContext) -> Tuple[bool, str]:
    """风控闸（trade 必经，契约 H）。闸未注入 ⇒ 一律拒绝（资金安全边界，fail-loud）。"""
    gate = components.get_risk_gate()
    if gate is None:
        return False, "风控闸未注入（components.register_risk_gate），trade 动作拒绝执行"
    try:
        verdict = gate.check(ctx, action)
    except Exception as e:                          # noqa: BLE001
        return False, f"风控闸异常(按拒绝处理): {type(e).__name__}: {e}"
    allowed = bool(getattr(verdict, "allowed", getattr(verdict, "ok", False)))
    reason = str(getattr(verdict, "reason", "") or "")
    return allowed, reason


# ═══════════════════════════════════════════════════════════════
#  执行管线（契约 G）
# ═══════════════════════════════════════════════════════════════


def _run_pipeline(job: dict, outcome: dict,
                  external_ctx: Optional[TriggerContext] = None):
    """契约 G 管线：质量闸 → 条件求值 → confirm 判定 → edge/level → 风控闸 → 动作。

    Args:
        external_ctx: scanner 命中时已算好的 TriggerContext（含 confirm_state）。
                     给定时直接复用，否则从零创建。

    outcome 约定（★ H2 记账口径）：
      ok=True 仅在「真正完成」时置位（含：判定未命中正常返回 / edge 冷却跳过）；
      否则 ok=False + error/status（error | undecidable | blocked）如实记账。
    """
    source = str(outcome.get("trigger_source") or "cron")
    manual = source == "manual"
    fired_at = datetime.now(TZ_CN)
    try:
        to_job = _to_job(job)
    except Exception as e:                          # noqa: BLE001
        outcome["error"] = e
        return
    src_map = {"cron": TriggerSource.CRON, "catchup": TriggerSource.CATCHUP,
               "manual": TriggerSource.MANUAL, "data_event": TriggerSource.DATA_EVENT,
               "agent_event": TriggerSource.AGENT_EVENT,
               "market_event": TriggerSource.MARKET_EVENT}
    if external_ctx is not None:
        # scanner 已算好 confirm_state / data_quality / eval_snapshot，直接复用
        ctx = external_ctx
    else:
        ctx = TriggerContext(job=to_job, source=src_map.get(source, TriggerSource.CRON),
                             fired_at=fired_at)
    # 注入 run_id 到 eval_snapshot（幂等键 action_key 的来源；idempotency.resolve_run_id 读这里）
    run_id = outcome.get("run_id")
    if run_id is not None:
        ctx.eval_snapshot["run_id"] = run_id
    outcome["ctx"] = ctx

    # ── 1) 数据质量闸（设计 §13.4；B 注入 get_data_quality_gate，可空时跳过）──
    #     原则：no data, no decision。BLOCKED ⇒ 不求值；DEGRADED ⇒ 仅 alert 动作。
    dq = DataQuality.CONFIRMED
    gate = components.get_data_quality_gate()
    if gate is not None:
        try:
            raw = gate(ctx)
            dq = raw if isinstance(raw, DataQuality) else DataQuality(str(raw))
        except Exception as e:                      # noqa: BLE001
            outcome["status"] = "blocked"
            outcome["error"] = f"数据质量闸异常(按 BLOCKED 处理): {e}"
            return
        if dq == DataQuality.BLOCKED:
            outcome["status"] = "blocked"
            outcome["error"] = "data_unavailable: 数据质量闸 BLOCKED，不求值"
            outcome["data_quality"] = dq
            return
    outcome["data_quality"] = dq

    actions = _actions_of(job)

    # ── 2) 条件求值 + 3) confirm 判定 + 4) edge/level ──
    detail: dict = {}
    if _has_condition(job):
        res, detail, err, err_kind = _eval_condition(job, ctx)
        if err is not None or res == EvalResult.UNDECIDABLE:
            # ★ H2：不可判定/求值错误一律非 ok 记账（undecidable 与 error 分开）
            outcome["status"] = err_kind or "undecidable"
            outcome["error"] = RuntimeError(err or "条件不可判定（数据不足/陈旧），不猜")
            outcome["eval_detail"] = detail
            return
        if res == EvalResult.FALSE:
            _reset_edge_state(job.get("id"))      # edge 复位（§13.1#1）
            outcome["ok"] = True
            outcome["result"] = "未命中"
            outcome["eval_detail"] = detail
            return
        outcome["hit"] = True
        outcome["eval_detail"] = detail
        # edge/level 语义（手动触发是显式意图，跳过抑制）
        if not manual:
            allow, reason = _edge_level_gate(job)
            if not allow:
                outcome["ok"] = True              # 正常抑制，不是错误
                outcome["status"] = "skipped"
                outcome["result"] = reason
                return

    # confirm 态（设计 §4）：scanner 已将 confirm_state 写入 ctx；预警态仅 alert 放行。
    # （旧版此处读 tick.extra["bar_closed"] 与 scanner 写入的 "bar_finalized" 键名不一致，
    #  导致 pre_alert 永远 False 成为死代码；统一改为直接读 ctx.confirm_state。）
    pre_alert = (ctx.confirm_state == "pre_alert")

    # ── 5) 风控闸（仅 trade）+ 6) 动作分发 ──
    action_results: List[ActionResult] = []
    ok_all = True
    first_err = ""
    for idx, action in enumerate(actions):
        atype = str(action.get("type") or "")
        if dq == DataQuality.DEGRADED and atype != "alert":
            action_results.append(ActionResult(
                action_type=atype, ok=False,
                detail="数据质量 DEGRADED：仅放行 alert 动作（§13.4）"))
            continue
        if pre_alert and atype != "alert":
            action_results.append(ActionResult(
                action_type=atype, ok=False,
                detail="预警态（bar 未定型）：仅放行 alert 动作（§4 confirm）"))
            continue
        if atype == "trade":
            allowed, reason = _risk_check(job, action, ctx)
            if not allowed:
                action_results.append(ActionResult(
                    action_type="trade", ok=False, detail=f"风控闸拒绝: {reason}"))
                outcome["status"] = "blocked"
                ok_all = False
                first_err = first_err or f"风控闸拒绝: {reason}"
                continue
        res = _dispatch_action(job, action, ctx, detail, idx)
        action_results.append(res)
        if not res.ok:
            ok_all = False
            first_err = first_err or res.detail

    outcome["action_results"] = [r.__dict__ for r in action_results]
    if not ok_all:
        outcome["error"] = RuntimeError(first_err or "动作执行失败")
        return
    outcome["ok"] = True
    outcome["result"] = "命中并执行 %d 个动作" % len(actions)

    # ── one_shot 命中消费（★ H1）：动作全部成功后消费，失败保留待下次重试 ──
    if _has_condition(job) and job.get("one_shot"):
        _consume_one_shot(job)

    _mark_fired(job.get("id"))        # fired 位/触发时间（edge/level + 展示）


# ═══════════════════════════════════════════════════════════════
#  统一执行包装器（附录 A2-7 / B2-5：定时/手动/补跑同一条路径）
# ═══════════════════════════════════════════════════════════════


def set_alert_notifier(fn) -> None:
    """注入告警推送实现（兼容旧名；真身是 components.register_alert_notifier）。"""
    components.register_alert_notifier(fn)


def _run_job(job: dict, trigger_source: str = "cron",
             fire_time=None, is_misfire: bool = False,
             force_mode: Optional[str] = None,
             external_ctx: Optional[TriggerContext] = None):
    """claim → 交易日闸 → 并发预算 → 管线执行(带超时) → 记账/SSE。

    语义要点：
      · one_shot 消费策略由 _claim_job/_consume_one_shot 分派（带条件=命中才消费）
      · 交易日闸只作用于 cron/catchup；手动触发是显式意图，直跑（附录 B2-5）
      · 超时：记 status=timeout 且**不释放锁/额度**，执行线程自然结束时释放
        （★ L2：额度释放在执行线程 finally，僵尸线程不再使并发预算失真）
      · 并发预算：超出 MAX_CONCURRENT_RUNS 排队，等待时长落 runs 表（附录 C1-15）
    """
    job_id = job.get("id", 0)
    job_name = job.get("name", "unknown")
    mode = force_mode or job.get("mode") or (
        (_actions_of(job) or [{}])[0].get("type") or "agent_prompt")

    # ── 交易日闸（手动触发豁免）──
    # 消费策略同 _claim_job：带条件任务未检查过绝不消费（保留行等下次），
    # 无条件 one_shot 跳过即消费（没有下次触发）。
    if trigger_source != "manual" and job.get("trading_days_only") and not _is_trading_day_today():
        if job.get("one_shot") and not _has_condition(job):
            _claim_job(job)     # 一次性任务没有下次触发：消费掉，如实记账
        _record_run(job_id=job_id, job_name=job_name, status="skipped_nontrading",
                    trigger_source=trigger_source, fire_time=fire_time, is_misfire=is_misfire)
        _publish(_make_event("job_skip", job_id, job_name,
                             mode=mode, reason="non_trading_day", trigger=trigger_source))
        logger.info("[TaskWorker] 非交易日跳过: %s", job_name)
        return

    # ── 并发预算（排队）──
    t_wait = _time.monotonic()
    _run_slots.acquire()
    queue_wait = _time.monotonic() - t_wait
    started = False
    try:
        # ── claim（以 DB 返回的完整行为准）──
        claimed = _claim_job(job)
        if claimed is None:
            _record_run(job_id=job_id, job_name=job_name, status="skipped_lock",
                        trigger_source=trigger_source, fire_time=fire_time,
                        is_misfire=is_misfire, queue_wait=queue_wait)
            logger.info("[TaskWorker] 未取得执行权(锁占用/已删除/已禁用): %s", job_name)
            return
        job = claimed
        job_id = job.get("id", job_id)
        job_name = job.get("name", job_name)
        token = job.get("__run_token", "")
        timeout = int(job.get("timeout_seconds") or 300)

        started_at = datetime.now(TZ_CN)
        _publish(_make_event("job_start", job_id, job_name,
                             mode=mode, trigger=trigger_source, is_misfire=is_misfire))

        # ── 预插 run 行获取 run_id（幂等键 action_key = f"{run_id}:{idx}" 的来源）──
        run_id = _record_run(job_id=job_id, job_name=job_name, status="running",
                             trigger_source=trigger_source, fire_time=fire_time,
                             started_at=started_at, is_misfire=is_misfire,
                             queue_wait=queue_wait, claim_token=token)

        outcome: Dict[str, Any] = {"ok": False, "result": None, "error": None,
                                   "trigger_source": trigger_source,
                                   "run_id": run_id}

        def _body():
            try:
                _run_pipeline(job, outcome, external_ctx=external_ctx)
            except Exception as e:               # noqa: BLE001 — 交给记账层
                outcome["error"] = e
            finally:
                # 执行线程自然结束才释放 claim/额度（超时后防双跑的关键）
                if token:
                    _release_claim(job_id, token)
                _run_slots.release()             # ★ L2

        th = threading.Thread(target=_body, daemon=True, name=f"task-run-{job_id}")
        th.start()
        started = True
        th.join(timeout=timeout)

        if th.is_alive():
            # 超时：如实记 timeout；锁/额度由 _body 的 finally 在线程真正结束时释放
            _record_run(job_id=job_id, job_name=job_name, status="timeout",
                        trigger_source=trigger_source, fire_time=fire_time,
                        started_at=started_at, is_misfire=is_misfire,
                        queue_wait=queue_wait, duration=_time.monotonic() - t_wait,
                        error=f"执行超时 {timeout}s（线程仍在收尾，锁随其结束释放）")
            _update_job_status(job_id, success=False, error=f"timeout {timeout}s")
            _publish(_make_event("job_error", job_id, job_name, mode=mode,
                                 trigger=trigger_source, error=f"timeout {timeout}s"))
            logger.warning("[TaskWorker] ⏱ 超时: %s (%ds)", job_name, timeout)
            return

        duration = _time.monotonic() - t_wait
        status = outcome.get("status") or ("ok" if outcome.get("ok") else "error")
        if outcome.get("ok"):
            preview = str(outcome.get("result") or "")[:500]
            _update_job_status(job_id, success=True)
            if run_id is not None:
                ok_persist = _update_run_status(run_id, status=status, duration=duration,
                                   output_preview=preview,
                                   data_quality=outcome.get("data_quality"),
                                   eval_trace=outcome.get("eval_detail"),
                                   action_results=outcome.get("action_results"))
                if not ok_persist:
                    logger.error("[TaskWorker] run 落账失败 job=%s run_id=%s（行停在 running）",
                                 job_id, run_id)
            _publish(_make_event("job_success", job_id, job_name,
                                 mode=mode, trigger=trigger_source,
                                 content_preview=preview))
            logger.info("[TaskWorker]  完成: %s（%s）", job_name, status)
        else:
            err = str(outcome.get("error") or "unknown")
            _update_job_status(job_id, success=False, error=err)
            if run_id is not None:
                ok_persist = _update_run_status(run_id, status=status, duration=duration,
                                   error=err,
                                   data_quality=outcome.get("data_quality"),
                                   eval_trace=outcome.get("eval_detail"),
                                   action_results=outcome.get("action_results"))
                if not ok_persist:
                    logger.error("[TaskWorker] run 落账失败 job=%s run_id=%s（行停在 running）",
                                 job_id, run_id)
            _publish(_make_event("job_error", job_id, job_name, mode=mode,
                                 trigger=trigger_source, error=err))
            logger.error("[TaskWorker]  失败: %s — %s", job_name, err)
    finally:
        if not started:
            _run_slots.release()


def execute_manual_job(job: Dict[str, Any]):
    """手动触发（公开入口，routes/cron.py 用）→ 统一包装器。

    ★ M5：不带 force_mode——按任务自身的动作/模式走完整管线（alert 任务照常
    做告警判定与推送，不再被强制按 prompt 烧 LLM）。手动触发跳过交易日闸与
    edge/level 抑制（显式意图），其余语义与定时执行一致。
    """
    _run_job(job, trigger_source="manual")


def _execute_prompt_job(job: Dict[str, Any]):
    """【废弃兼容名】旧 routes 借用的私有名（契约登记）。透传任务自身模式（M5）。"""
    _run_job(job, trigger_source="manual")


def _execute_function_job(job: Dict[str, Any]):
    """【废弃兼容名】旧 routes 借用的私有名（契约登记）。透传任务自身模式（M5）。"""
    _run_job(job, trigger_source="manual")


# ═══════════════════════════════════════════════════════════════
#  调度核心：APScheduler DateTrigger 链 + 对账循环（附录 B1-2）
#  每个 gunicorn worker 各跑一份，靠 claim 竞争夺执行权（附录 A7-2）
# ═══════════════════════════════════════════════════════════════

_scheduler = None
_known_sigs: Dict[int, str] = {}
_arm_stamps: Dict[int, int] = {}      # ★ M4：武装版本戳（撤武装前校验新鲜度）
_arm_counter = 0
_sched_lock = threading.RLock()       # ★ M4：对账段内可重入（快照+清理原子化）
_stop_event = threading.Event()
_reconcile_thread: Optional[threading.Thread] = None


def _job_signature(row: dict) -> str:
    return repr((row.get("trigger_spec"), row.get("actions"), row.get("condition"),
                 row.get("risk"), row.get("one_shot"), row.get("session_id"),
                 row.get("timeout_seconds"), row.get("trading_days_only"),
                 row.get("misfire_grace_time"), row.get("trigger_mode"),
                 row.get("remind_interval_sec"), row.get("confirm_mode"),
                 row.get("priority"), row.get("max_fires_per_day"),
                 row.get("cooldown_sec"), row.get("enabled")))


#: 武装时的搜索窗口：比 next_cron_time 公共契约（62 天）宽，合法的稀疏表达式
#: （如年度 `0 9 1 1 *`）也能武装；62 天窗口返回 None ≠ 非法，不得误禁用。
_ARM_SEARCH_DAYS = 400


def _arm_job(row: dict):
    """为单个任务武装下次触发（时间型 DateTrigger 链式；其余走 TriggerAdapter）。"""
    global _scheduler, _arm_counter
    if _scheduler is None:
        return
    job_id = row["id"]
    now = datetime.now(TZ_CN)
    spec = _spec_of(row)
    ttype = str(spec.get("type") or "cron")

    if ttype not in ("cron", "interval", "once"):
        # 行情/形态/事件/agent 型：由注册的触发适配器武装（B/编排者注入）
        adapter = components.get_trigger_adapter(ttype)
        if adapter is not None:
            try:
                adapter.arm(_to_job(row))
                with _sched_lock:
                    _known_sigs[job_id] = _job_signature(row)
                    _arm_counter += 1
                    _arm_stamps[job_id] = _arm_counter
            except Exception as e:                  # noqa: BLE001
                logger.error("[TaskWorker] 触发适配器武装失败 job=%s: %s", job_id, e)
        else:
            logger.debug("[TaskWorker] 触发形态 %s 无适配器，暂不武装 job=%s"
                         "（B/编排者注入后由对账循环补武装）", ttype, job_id)
        return

    nxt = _next_run_time(row, now, max_search_days=_ARM_SEARCH_DAYS)
    if nxt is None:
        # 附录 A7-3：**真非法**才禁用；合法但窗口内无匹配（如 2/29）只跳过不武装
        if ttype == "cron" and _sched.trigger_from_expr(spec.get("cron") or "") is None:
            _disable_job(job_id, spec.get("cron") or "")
        else:
            logger.warning("[TaskWorker] 任务 %s 合法但 %d 天内无触发点，暂不武装",
                           job_id, _ARM_SEARCH_DAYS)
        return
    grace = row.get("misfire_grace_time")
    if grace is None:
        grace = _sched.DEFAULT_MISFIRE_GRACE
    with _sched_lock:
        _scheduler.add_job(
            _on_fire, trigger="date", run_date=nxt,
            id=f"cron-{job_id}", args=[job_id, nxt],
            replace_existing=True, coalesce=True, max_instances=1,
            misfire_grace_time=int(grace),
        )
        _known_sigs[job_id] = _job_signature(row)
        _arm_counter += 1
        _arm_stamps[job_id] = _arm_counter       # ★ M4 版本戳
    # next_run 仅展示（附录 A2-6：表达式是唯一真源）
    if row.get("next_run") != nxt:
        try:
            from app.utils.db import get_db_connection
            with get_db_connection() as conn:
                cur = conn.cursor()
                cur.execute("UPDATE qd_jobs SET next_run = %s WHERE id = %s",
                            (nxt, job_id))
                conn.commit()
        except Exception as e:                  # noqa: BLE001
            logger.debug("[TaskWorker] next_run 回写失败(展示用,忽略): %s", e)


def _on_fire(job_id: int, planned_fire_time=None):
    """触发点回调：以 DB 当前行状态为准（enabled/one_shot/参数都可能已变）。"""
    row = _load_job_row(job_id)
    if not row or not row.get("enabled"):
        return
    _run_job(row, trigger_source="cron", fire_time=planned_fire_time)


def _unschedule_aps(job_id: int):
    global _scheduler
    with _sched_lock:
        _known_sigs.pop(job_id, None)
        _arm_stamps.pop(job_id, None)
        if _scheduler is not None:
            try:
                _scheduler.remove_job(f"cron-{job_id}")
            except Exception:                      # noqa: BLE001
                pass
    adapter = components.get_trigger_adapter("market")   # 非时间型统一 disarm 钩子
    if adapter is not None:
        try:
            adapter.disarm(job_id)
        except Exception:                          # noqa: BLE001
            pass


def _reconcile_once():
    """DB ⇄ 内存 trigger 对账（多 worker CRUD 传播，附录 B1-2）。

    ★ M4 竞态修复：撤武装前校验版本戳——若任务在「本次快照之后」被
    schedule_job_from_db 并发武装（_arm_stamps > baseline），不得误撤
    （旧实现在 45s 对账窗口内会把刚武装的新任务撤掉 ⇒ 窗口内触发静默丢失）。
    """
    global _scheduler, _arm_counter
    with _sched_lock:
        baseline = _arm_counter          # ★ M4：基线取在快照之前
    rows = _load_enabled_jobs()
    seen = set()
    for row in rows:
        job_id = row["id"]
        seen.add(job_id)
        now = datetime.now(TZ_CN)
        spec = _spec_of(row)
        ttype = str(spec.get("type") or "cron")
        if ttype in ("cron", "interval", "once"):
            nxt = _next_run_time(row, now, max_search_days=_ARM_SEARCH_DAYS)
            if nxt is None:
                if ttype == "cron" and _sched.trigger_from_expr(spec.get("cron") or "") is None:
                    _disable_job(job_id, spec.get("cron") or "")   # 附录 A7-3（真非法）
                    _unschedule_aps(job_id)
                # 合法但稀疏/非时间型：保持现状，下轮对账再试
                continue
            existing = None
            with _sched_lock:
                if _scheduler is not None:
                    existing = _scheduler.get_job(f"cron-{job_id}")
            if (existing is not None
                    and _known_sigs.get(job_id) == _job_signature(row)
                    and getattr(existing, "next_run_time", None) == nxt):
                continue   # 无变化
        _arm_job(row)
    # 已删除/禁用的任务撤武装（★ M4：快照后被并发武装的不动）
    with _sched_lock:
        stale = [jid for jid in list(_known_sigs.keys())
                 if jid not in seen and _arm_stamps.get(jid, 0) <= baseline]
    for job_id in stale:
        _unschedule_aps(job_id)


def _cleanup_runs():
    """runs 表保留策略（附录 B3-11）。"""
    try:
        from app.utils.db import get_db_connection
        cutoff = datetime.now(TZ_CN) - timedelta(days=RUNS_KEEP_DAYS)
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM qd_job_runs WHERE started_at < %s", (cutoff,))
            conn.commit()
    except Exception as e:                          # noqa: BLE001
        logger.debug("[TaskWorker] runs 清理失败(忽略): %s", e)


def _catchup_missed():
    """重启 catch-up（附录 B1-3）：DB next_run 已过期的触发补跑/记 missed。

    宽限内 ⇒ 补跑一次（is_misfire=True，claim 防多进程重复补）；
    超宽限 ⇒ 记 missed；one_shot 过期 ⇒ 记完清掉（没有下次触发了）。
    带条件的一次性任务除外——条件未检查过，保留行等下次。
    """
    now = datetime.now(TZ_CN)
    for row in _load_enabled_jobs():
        nxt = _as_aware(row.get("next_run"))
        if not nxt or nxt >= now:
            continue
        last = _as_aware(row.get("last_run_at"))
        if last is not None and last >= nxt:
            # 该计划触发**已执行过**：_on_fire 后 next_run 要等 ≤对账周期才回写，
            # 此窗口内重启 ⇒ 旧行为会补跑刚完成的任务（grace 内）或误记 missed。
            continue
        grace = row.get("misfire_grace_time")
        if grace is None:
            grace = _sched.DEFAULT_MISFIRE_GRACE
        late = (now - nxt).total_seconds()
        if late <= int(grace):
            logger.info("[TaskWorker] catch-up 补跑: %s（错过 %.0f 分钟）",
                        row.get("name"), late / 60)
            threading.Thread(target=_run_job, args=(row,), daemon=True,
                             kwargs={"trigger_source": "catchup", "fire_time": nxt,
                                     "is_misfire": True},
                             name=f"task-catchup-{row['id']}").start()
        else:
            _record_run(job_id=row["id"], job_name=row.get("name"), status="missed",
                        trigger_source="catchup", fire_time=nxt, is_misfire=True,
                        error=f"超出补跑宽限 {grace}s（错过 {int(late)}s）")
            _publish(_make_event("job_missed", row["id"], row.get("name", "?"),
                                 mode=str(row.get("mode") or "job"), missed_seconds=int(late)))
            # 一次性任务过期：消费掉（claim 即删除）——带条件的除外（未检查过，保留）
            if row.get("one_shot") and not _has_condition(row):
                _claim_job(row)


# ═══════════════════════════════════════════════════════════════
#  进程内 MISSED / MAX_INSTANCES 监听（附录 A2-5 + ★ L4）
#  与 _catchup_missed 互补：listener 覆盖**进程活着但超宽限**的错过
#  （睡眠/卡顿/排队过久）；catch-up 覆盖**重启窗口**。缺一即静默丢触发。
# ═══════════════════════════════════════════════════════════════


def _on_job_missed(event):
    """APScheduler 报告错过触发（超出 misfire 宽限）→ 落账 missed + SSE。"""
    try:
        raw = str(getattr(event.job, "id", "") or "")
        if not raw.startswith("cron-"):
            return
        job_id = int(raw.split("-", 1)[1])
    except (ValueError, IndexError):
        return
    row = _load_job_row(job_id) or {"id": job_id, "name": "?", "mode": "prompt",
                                    "one_shot": False, "enabled": True}
    fire = _as_aware(getattr(event, "scheduled_run_time", None))
    late_s = (datetime.now(TZ_CN) - fire).total_seconds() if fire else None
    err = "进程内错过触发（超出 misfire 宽限）"
    if late_s is not None:
        err += f"，已过 {int(late_s)}s"
    _record_run(job_id=job_id, job_name=row.get("name", "?"), status="missed",
                trigger_source="cron", fire_time=fire, is_misfire=True, error=err)
    _publish(_make_event("job_missed", job_id, row.get("name", "?"),
                         mode=str(row.get("mode") or "job"),
                         missed_seconds=int(late_s) if late_s is not None else None))
    logger.warning("[TaskWorker] ⚠ 进程内错过触发: %s（%s）", row.get("name", "?"), err)
    # 一次性任务消费掉（不留残行）——带条件的除外（条件未检查过，保留行等下次）
    if row.get("one_shot") and not _has_condition(row):
        _claim_job(row)


def _on_job_max_instances(event):
    """★ L4：同任务前一实例未结束被 max_instances=1 跳过 ⇒ 落账 + SSE（不静默丢）。"""
    try:
        raw = str(getattr(event.job, "id", "") or "")
        if not raw.startswith("cron-"):
            return
        job_id = int(raw.split("-", 1)[1])
    except (ValueError, IndexError):
        return
    row = _load_job_row(job_id) or {"id": job_id, "name": "?"}
    err = "前一实例未结束，本次触发被 max_instances 跳过"
    _record_run(job_id=job_id, job_name=row.get("name", "?"), status="skipped",
                trigger_source="cron", error=err)
    _publish(_make_event("job_skip", job_id, row.get("name", "?"),
                         reason="max_instances"))
    logger.warning("[TaskWorker] ⚠ 触发被 max_instances 跳过: %s", row.get("name", "?"))


def _attach_listeners(scheduler):
    """挂 APScheduler 事件监听（_boot 启动调度器前调用一次）。"""
    from apscheduler.events import EVENT_JOB_MAX_INSTANCES, EVENT_JOB_MISSED
    scheduler.add_listener(_on_job_missed, EVENT_JOB_MISSED)
    scheduler.add_listener(_on_job_max_instances, EVENT_JOB_MAX_INSTANCES)


# ═══════════════════════════════════════════════════════════════
#  对外接口（契约：tests/test_v6_cron_boundary.py 钉住）
# ═══════════════════════════════════════════════════════════════


def schedule_job_from_db(job_id: int):
    """外部调用：任务创建/更新后，立即重算并武装。"""
    row = _load_job_row(job_id)
    if not row or not row.get("enabled"):
        _unschedule_aps(job_id)
        return
    _arm_job(row)


def unschedule_job(job_id: int):
    """外部调用：任务删除/禁用后，撤销武装。"""
    _unschedule_aps(job_id)
    logger.info("[TaskWorker] 已取消任务 %s 的调度", job_id)


def get_scheduled_jobs() -> List[dict]:
    """健康检查用（routes/health.py 消费 job_id/timer_name/alive 三个键，勿改）。"""
    global _scheduler
    if _scheduler is None:
        return []
    out = []
    with _sched_lock:
        jobs = list(_scheduler.get_jobs())
    for j in jobs:
        if not str(j.id).startswith("cron-"):
            continue
        try:
            jid = int(str(j.id).split("-", 1)[1])
        except (ValueError, IndexError):
            continue
        out.append({"job_id": jid, "timer_name": j.id, "alive": bool(_scheduler.running)})
    return out


# ═══════════════════════════════════════════════════════════════
#  启动 / 停止
# ═══════════════════════════════════════════════════════════════

_worker_started = False


def _wait_db_ready(max_try: int = 60, interval: float = 2.0) -> bool:
    """DB-ready 轮询（替换旧 sleep(10) 硬编码；compose 里 DB 起慢不丢首跑）。"""
    for _ in range(max_try):
        try:
            from app.utils.db import get_db_connection
            with get_db_connection() as conn:
                conn.cursor().execute("SELECT 1")
            return True
        except Exception:                              # noqa: BLE001
            _time.sleep(interval)
    return False


def start_cron_worker():
    """启动任务执行机（app/__init__.py 调用）。幂等。保留旧名（契约导出面）。"""
    global _worker_started, _scheduler, _reconcile_thread
    if _worker_started:
        return
    _worker_started = True

    def _boot():
        global _scheduler
        if not _wait_db_ready():
            logger.error("[TaskWorker] DB 始终未就绪，调度器不启动")
            return
        _ensure_task_schema()
        _catchup_missed()
        _scheduler = _sched.make_scheduler()
        _attach_listeners(_scheduler)
        _scheduler.start()
        _reconcile_once()
        logger.info("[TaskWorker] 已启动（对账周期 %ds, 并发 %d, claim margin %ds）",
                    RECONCILE_SECONDS, MAX_CONCURRENT_RUNS, CLAIM_MARGIN_SECONDS)
        while not _stop_event.is_set():
            _stop_event.wait(RECONCILE_SECONDS)
            if _stop_event.is_set():
                break
            try:
                _reconcile_once()
                _cleanup_runs()
            except Exception as e:                     # noqa: BLE001
                logger.error("[TaskWorker] 对账异常: %s", e, exc_info=True)

    _reconcile_thread = threading.Thread(target=_boot, daemon=True, name="task-worker-init")
    _reconcile_thread.start()
    logger.info("[TaskWorker] 执行机启动中（DB-ready 后接管）")


def stop_cron_worker():
    global _scheduler
    _stop_event.set()
    with _sched_lock:
        if _scheduler is not None:
            try:
                _scheduler.shutdown(wait=False)
            except Exception:                          # noqa: BLE001
                pass
            _scheduler = None
        _known_sigs.clear()
        _arm_stamps.clear()
    logger.info("[TaskWorker] 已停止所有定时任务")
