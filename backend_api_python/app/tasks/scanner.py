# -*- coding: utf-8 -*-
"""
scanner.py — 条件扫描器（设计 §13.2#5 分桶/粗筛→精算、#8 leader、§13.1#1 edge/level、
§4 信号确认两态、§13.4 数据质量闸、§13.5#15 事件只是唤醒、#16 market-level）

作用：订阅数据事件总线 → symbol 分桶唤醒 → 粗筛（字段级阈值）→ 精算（DSL+指标）
     → 命中后产出 TriggerContext（eval_snapshot 留痕、confirm_state、data_quality）
     → 交给执行管线（components.get_fire_function()，A 工作流的 worker 入口）。

关键设计：
  · **事件只是唤醒提示，状态真源在 DB**（§13.5#15）：求值输入以 TickContext/DB 快照
    为准，事件 payload 只带定位信息；丢事件=45s 兜底唤醒后从 tick_provider 对账，
    不漏判。兜底路径与事件路径走**同一条**求值管线，避免双实现漂移。
  · **分桶**（§13.2#5）：(symbol, timeframe) 桶 + 通配桶（symbols 为空）+ market 桶。
    复杂度 O(命中桶) 而非 O(任务数×数据量)。桶内先粗筛（compiled.might_match）再精算。
  · **数据质量闸**（§13.4）在精算前：BLOCKED → 不求值（run 记 data_unavailable）；
    DEGRADED → 求值但 TriggerContext.data_quality=DEGRADED（下游只放 alert，冻结 trade）。
  · **edge/level**（§13.1#1）：edge 命中置 fired 位、条件复位（明确 FALSE）才再武装；
    level 按 remind_interval_sec 重复。UNDECIDABLE **既不触发也不复位**（复位要求
    确定性 FALSE——宁可漏触发不假触发）。
  · **confirm 两态**（§4）：confirm=bar_close 且当前 bar 未定型 → confirm_state=
    'pre_alert'（仅 alert 动作放行，动作层按此过滤）；bar 定型后命中 → 'confirmed'。
  · **leader 选主**（§13.2#8）：PG advisory lock（懒加载 psycopg2）；无 DB 降级
    单进程模式（AlwaysLeader）。⚠️ 已知取舍（§13.5#17）：leader 挂掉无故障转移，
    接受分钟级停摆（下次进程/兜底扫描接管），watchdog 租约留待后续。
  · **fired 位持久化取舍**：默认内存 MemoryStateStore（重启丢状态 → edge 任务可能
    多触发一次，但下游 confirm/风控/幂等三道闸兜底）；提供 PgStateStore（qd_risk_state）
    接口供集成阶段换持久化，避免"内存态风控=重启即额度重置"同类坑。

坑点：
  · fire_fn 走 duck-typing try-import（app.tasks.components 是 A 工作流产物）：
    拿不到时记录 fire_unavailable 不抛异常，单测注入 stub。
  · eval_snapshot 必须留痕求值现场（价格/指标/三态结果/质量原因）——P4 自动交易
    无此不可审计（§13.3#10），从 P2 起就要带。
  · 粗筛谓词是必要条件（parser 保证只从顶层 AND 提取），粗筛拒绝=确定不命中；
    但字段缺失时粗筛放行，别把粗筛当求值用。
  · TriggerContext.job 是 types.Job（执行管线要 actions/risk）；CompiledJob 只是
    扫描侧编译物。register 同时收两者，缺 Job 时合成占位（actions=[]，仅供测试/预览）。

  · **连接工厂口径契约（2026-12-01 修，接线必读）**：全任务域只认两种 DB 口径——
    ①短事务 `with conn_factory() as conn`（= app.utils.db.get_db_connection 式；
    PgStateStore / agent_trigger / bridge 统一用它）；②长持有 `hold_conn_factory() -> 裸连接`
    （= get_pg_connection_sync 式，**仅 PgAdvisoryLeader**，advisory lock 必须持会话）。
    传错口径 fail-fast 报错，不许静默降级。另：idempotency/risk 的 set_db_exec 是第三种
    rows 语义口（设计使然），接线时用同一工厂包一层，勿再造第四种。

来源：OpenClaw assistant / 后端B条件引擎（多形态任务调度）/ 2026-11-28
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Tuple

from app.tasks.bus import (
    KIND_CUSTOM, KIND_FALLBACK, KIND_MARKET_REFRESH, KIND_SOURCE_HB, KIND_TICK,
    DataEvent, DataEventBus,
)
from app.tasks.conditions import dsl
from app.tasks.conditions.data_quality import DataQualityGate
from app.tasks.conditions.indicators import IndicatorEngine
from app.tasks.conditions.parser import CompiledJob
from app.tasks.types import (
    ConfirmMode, DataQuality, EvalResult, Job, TickContext, TriggerContext,
    TriggerMode, TriggerSource, TriggerSpec,
)

logger = logging.getLogger(__name__)

__all__ = [
    "ConditionScanner", "FiredRecord", "AlwaysLeader", "PgAdvisoryLeader",
    "MemoryStateStore", "PgStateStore", "StateStore", "FireFn", "get_default_scanner",
]

FireFn = Callable[[TriggerContext], Any]
_TZ = timezone.utc


def _utcnow() -> datetime:
    return datetime.now(_TZ)


# ═══════════════════════════════════════════════════════════════
#  状态存储（edge fired 位 / level 上次触发时刻）
# ═══════════════════════════════════════════════════════════════

class StateStore(Protocol):
    def load(self, key: str) -> Optional[Dict[str, Any]]: ...
    def save(self, key: str, value: Dict[str, Any]) -> None: ...
    def clear(self, key: str) -> None: ...


class MemoryStateStore:
    """默认：内存态。重启丢 edge 状态（取舍见模块头）。线程安全。"""

    def __init__(self) -> None:
        self._d: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def load(self, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            v = self._d.get(key)
            return dict(v) if v is not None else None

    def save(self, key: str, value: Dict[str, Any]) -> None:
        with self._lock:
            self._d[key] = dict(value)

    def clear(self, key: str) -> None:
        with self._lock:
            self._d.pop(key, None)


def _row_cell(row: Any, idx: int, key: str) -> Any:
    """行取值：兼容 tuple 行（裸游标）与 dict 行（RealDictCursor/PostgresCursor）。"""
    if row is None:
        return None
    if isinstance(row, Mapping):
        return row.get(key)
    try:
        return row[idx]
    except (IndexError, TypeError):
        return None


def _close_quiet(obj: Any) -> None:
    try:
        obj.close()
    except Exception:                           # noqa: BLE001 — 归还/清理失败不阻断
        pass


class PgStateStore:
    """qd_risk_state 持久化（契约 D：key TEXT PRIMARY KEY, value JSONB）。

    连接口径：**短事务 with 工厂**（契约见模块头），即 `with conn_factory() as conn`；
    注入 `app.utils.db.get_db_connection` 或等价包装。游标不用 with（PostgresCursor
    无上下文协议），统一 _close_quiet 清理。
    """

    def __init__(self, conn_factory: Callable[[], Any], namespace: str = "scanner") -> None:
        self._conn_factory = conn_factory
        self._ns = namespace

    def _key(self, key: str) -> str:
        return "%s:%s" % (self._ns, key)

    def load(self, key: str) -> Optional[Dict[str, Any]]:
        with self._conn_factory() as conn:
            cur = conn.cursor()
            try:
                cur.execute("SELECT value FROM qd_risk_state WHERE key=%s", (self._key(key),))
                row = cur.fetchone()
            finally:
                _close_quiet(cur)
        val = _row_cell(row, 0, "value")
        if val is None:
            return None
        if isinstance(val, str):
            import json
            try:
                val = json.loads(val)
            except ValueError:
                return {"value": val}
        return dict(val)

    def save(self, key: str, value: Dict[str, Any]) -> None:
        import json
        with self._conn_factory() as conn:
            cur = conn.cursor()
            try:
                cur.execute(
                    "INSERT INTO qd_risk_state(key,value,updated_at) VALUES(%s,%s,NOW()) "
                    "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=NOW()",
                    (self._key(key), json.dumps(value, ensure_ascii=False, default=str)))
                conn.commit()
            finally:
                _close_quiet(cur)

    def clear(self, key: str) -> None:
        with self._conn_factory() as conn:
            cur = conn.cursor()
            try:
                cur.execute("DELETE FROM qd_risk_state WHERE key=%s", (self._key(key),))
                conn.commit()
            finally:
                _close_quiet(cur)


# ═══════════════════════════════════════════════════════════════
#  Leader 选主（§13.2#8）
# ═══════════════════════════════════════════════════════════════

class LeaderLock(Protocol):
    def is_leader(self) -> bool: ...


class AlwaysLeader:
    """单进程/无 DB 降级：永远是 leader。"""

    def is_leader(self) -> bool:
        return True


class PgAdvisoryLeader:
    """PG advisory lock 选主（跨 worker 仅 leader 扫描）。

    用法：进程启动时 try_acquire()；is_leader() 每次扫描前轻查（带周期复核）。

    **连接工厂口径（2026-12-01 修，接线契约）**：advisory lock 是会话级锁，必须
    **长持有**一个专用连接 ⇒ 本类只收 `hold_conn_factory: () -> 裸连接`
    （`app.utils.db.get_pg_connection_sync` 式；连接由本类代管，持锁期间不归还）。
    **不是**短事务的 `with conn_factory() as conn` 口径（那是 PgStateStore/
    agent_trigger/bridge 的统一口径，见模块头）。传错口径（如 get_db_connection）
    ⇒ **fail-fast ValueError**，不许静默降级成"人人 leader"。

    ⚠ 已知取舍（§13.5#17）：leader 崩溃后锁随连接释放，接管延迟=新进程起来的
    时间；不做租约/watchdog（接受分钟级停摆）。无 DB（连接失败）→ 降级单进程
    模式（AlwaysLeader），但**响亮记 error 并暴露 status()**；strict=True 时
    （多 worker 部署）取锁失败直接抛错，拒绝降级。
    """

    _LOCK_KEY = 0x51445342  # 'QDSB'

    def __init__(self, hold_conn_factory: Optional[Callable[[], Any]] = None,
                 *, strict: bool = False, recheck_interval_sec: float = 60.0,
                 conn_factory: Optional[Callable[[], Any]] = None) -> None:
        #: 长持有工厂（裸连接）；conn_factory 为旧参数名兼容别名（2026-12-01 起弃用）
        self._hold_conn_factory = hold_conn_factory or conn_factory
        self._strict = bool(strict)
        self._recheck_interval_sec = float(recheck_interval_sec)
        self._conn = None
        self._held = False
        self._last_verify = 0.0
        self._degraded = self._hold_conn_factory is None
        self._degraded_reason = "no hold_conn_factory（单进程模式）" if self._degraded else ""

    def try_acquire(self) -> bool:
        if self._degraded:
            return True
        conn = None
        try:
            conn = self._hold_conn_factory()
            if not (callable(getattr(conn, "cursor", None))
                    and callable(getattr(conn, "close", None))):
                # 口径错=接线 bug，fail-fast（不进降级分支，那是给 DB 故障的）
                raise ValueError(
                    "hold_conn_factory 口径错误：PgAdvisoryLeader 需要长持有裸连接"
                    "（get_pg_connection_sync 式），收到 %r —— 短事务工厂请用"
                    " `with conn_factory() as conn` 口径（PgStateStore/agent_trigger）"
                    % type(conn).__name__)
            cur = conn.cursor()
            try:
                cur.execute("SELECT pg_try_advisory_lock(%s)", (self._LOCK_KEY,))
                row = cur.fetchone()
            finally:
                _close_quiet(cur)
            self._held = bool(_row_cell(row, 0, "pg_try_advisory_lock"))
            if self._held:
                self._conn = conn   # 持锁期间不能还连接
                self._last_verify = time.monotonic()
            else:
                conn.close()
            return self._held
        except ValueError:
            raise                       # 口径/用法错误，绝不吞
        except Exception as e:          # noqa: BLE001 — DB 故障才降级（响亮）
            if conn is not None:
                _close_quiet(conn)
            self._degraded_reason = "%s: %s" % (type(e).__name__, e)
            if self._strict:
                raise RuntimeError(
                    "PgAdvisoryLeader 取锁失败且 strict=True，拒绝降级为人人都 leader: %s"
                    % self._degraded_reason) from e
            self._degraded = True       # 无 DB → 降级单进程
            self._held = True
            logger.error(
                "[Scanner] leader 选主不可用，降级为单进程模式（人人都 leader）：%s"
                " —— 多 worker 部署请修复 DB 并以 strict=True 启动",
                self._degraded_reason)
            return self._held

    def is_leader(self) -> bool:
        if self._degraded:
            return True
        if not self._held:
            return False
        # 周期复核（评审R2 M-R2-7）：锁随会话释放——连接死了必须让位并尝试重取，
        # 不做"一次获取终身信任"（否则与新 leader 双扫描）
        if time.monotonic() - self._last_verify >= self._recheck_interval_sec:
            if self._verify_held():
                self._last_verify = time.monotonic()
            else:
                logger.warning("[Scanner] leader 锁连接失效，让位并尝试重取（%s）",
                               self._degraded_reason)
                self._release_conn()
                return self.try_acquire()
        return self._held

    def _verify_held(self) -> bool:
        """轻量复核：持锁连接还能跑查询（SELECT 1）。失败=锁可能已随会话释放。"""
        try:
            cur = self._conn.cursor()
            try:
                cur.execute("SELECT 1")
                cur.fetchone()
            finally:
                _close_quiet(cur)
            return True
        except Exception as e:          # noqa: BLE001
            self._degraded_reason = "verify failed: %s: %s" % (type(e).__name__, e)
            return False

    def _release_conn(self) -> None:
        self._held = False
        if self._conn is not None:
            _close_quiet(self._conn)
            self._conn = None

    def status(self) -> Dict[str, Any]:
        """health 观测（§13.3#12）：降级/持锁状态，禁止静默。"""
        return {"held": self._held, "degraded": self._degraded,
                "degraded_reason": self._degraded_reason, "strict": self._strict}

# ═══════════════════════════════════════════════════════════════
#  触发记录
# ═══════════════════════════════════════════════════════════════

@dataclass
class FiredRecord:
    """一次命中的产出（交给执行管线前的现场）。"""
    job_id: int
    symbol: Optional[str]
    fired_at: datetime
    confirm_state: str
    data_quality: DataQuality
    source: TriggerSource
    ctx: Optional[TriggerContext] = None
    delivered: bool = False
    detail: str = ""


# ═══════════════════════════════════════════════════════════════
#  扫描器
# ═══════════════════════════════════════════════════════════════

class ConditionScanner:
    """条件扫描器单例（§13.2#8）：数据事件 → 分桶求值 → TriggerContext。"""

    def __init__(self, bus: Optional[DataEventBus] = None,
                 quality_gate: Optional[DataQualityGate] = None,
                 indicators: Optional[IndicatorEngine] = None,
                 fire_fn: Optional[FireFn] = None,
                 state_store: Optional[StateStore] = None,
                 leader: Optional[LeaderLock] = None,
                 tick_provider: Optional[Callable[[str, str], Optional[TickContext]]] = None,
                 now_fn: Optional[Callable[[], datetime]] = None):
        self.bus = bus or DataEventBus()
        self.gate = quality_gate or DataQualityGate()
        self.indicators = indicators or IndicatorEngine()
        self._fire_fn = fire_fn
        self.state_store = state_store or MemoryStateStore()
        self.leader = leader or AlwaysLeader()
        #: 兜底对账用：从 DB 真源取最新 tick（§13.5#15）；None=只做事件驱动
        self.tick_provider = tick_provider
        self._now = now_fn or _utcnow
        self._lock = threading.Lock()
        self._buckets: Dict[Tuple[str, str], Dict[int, CompiledJob]] = {}
        self._wildcards: Dict[str, Dict[int, CompiledJob]] = {}   # timeframe → jobs
        self._market_jobs: Dict[int, CompiledJob] = {}
        self._jobs: Dict[int, Job] = {}                            # 执行管线要的完整 Job
        self._state_keys: Dict[int, set] = {}                      # job → 用过的状态键
        self._stats = {
            "wakes": 0, "evaluated": 0, "coarse_rejects": 0, "fired": 0,
            "false": 0, "undecidable": 0, "blocked_skips": 0, "degraded_fires": 0,
            "pre_alerts": 0, "fire_unavailable": 0, "not_leader": 0, "market_fired": 0,
            "errors": 0,
        }

    # ── 注册（market_trigger.arm/disarm 落点）────────────────────────

    def register(self, compiled: CompiledJob, job: Optional[Job] = None) -> None:
        with self._lock:
            self._jobs[compiled.job_id] = job or _synthesize_job(compiled)
            if compiled.kind == "market":
                self._market_jobs[compiled.job_id] = compiled
                return
            if compiled.symbols:
                for key in compiled.bucket_keys:
                    self._buckets.setdefault(key, {})[compiled.job_id] = compiled
            else:
                self._wildcards.setdefault(compiled.timeframe, {})[compiled.job_id] = compiled

    def unregister(self, job_id: int) -> None:
        with self._lock:
            self._jobs.pop(job_id, None)
            self._market_jobs.pop(job_id, None)
            for bucket in self._buckets.values():
                bucket.pop(job_id, None)
            for bucket in self._wildcards.values():
                bucket.pop(job_id, None)
            stale_keys = self._state_keys.pop(job_id, set())
        for k in stale_keys:
            self.state_store.clear(k)

    def registered_ids(self) -> List[int]:
        with self._lock:
            return sorted(set(self._jobs))

    # ── 事件入口 ──────────────────────────────────────────────────────

    def on_event(self, event: DataEvent) -> List[FiredRecord]:
        """数据事件 → 求值。返回本次触发记录（交给执行管线的现场）。"""
        with self._lock:
            self._stats["wakes"] += 1
        if not self.leader.is_leader():
            with self._lock:
                self._stats["not_leader"] += 1
            return []
        try:
            if event.kind == KIND_TICK and event.tick is not None:
                return self._scan_tick(event.tick, TriggerSource.DATA_EVENT)
            if event.kind == KIND_MARKET_REFRESH:
                return self._scan_market(event)
            if event.kind == KIND_SOURCE_HB:
                source = event.payload.get("source")
                if source:
                    self.gate.heartbeat(str(source), event.ts)
                return []
            if event.kind == KIND_CUSTOM:
                # mark_event 收编的事件型：payload 里带 symbol/timeframe → 走 tick 路径
                # （事件唤醒进求值链，否则 KIND_CUSTOM 永远被丢弃）
                if event.tick is not None:
                    return self._scan_tick(event.tick, TriggerSource.DATA_EVENT)
                return self._scan_fallback()
            if event.kind == KIND_FALLBACK:
                return self._scan_fallback()
        except Exception:
            # 扫描器单拍异常不炸总线循环（无 DB/Flask 依赖，此处仅兜底留痕）
            with self._lock:
                self._stats["errors"] += 1
        return []

    def run_forever(self, stop: Optional[threading.Event] = None) -> None:
        """消费总线流（事件 + 45s 兜底）。阻塞式，放 worker 线程跑。"""
        for ev in self.bus.stream(stop=stop):
            self.on_event(ev)

    # ── 求值管线（事件路径与兜底路径共用）────────────────────────────

    def _iter_jobs(self, symbol: str, timeframe: str) -> List[CompiledJob]:
        with self._lock:
            exact = list(self._buckets.get((symbol, timeframe), {}).values())
            wild = list(self._wildcards.get(timeframe, {}).values())
        seen = set()
        out = []
        for j in exact + wild:
            if j.job_id not in seen:
                seen.add(j.job_id)
                out.append(j)
        return out

    def _scan_tick(self, tick: TickContext, source: TriggerSource) -> List[FiredRecord]:
        # 数据质量闸先走（观测 + 裁决）：BLOCKED 不求值（§13.4 no data, no decision）
        report = self.gate.observe_tick(tick)
        fired: List[FiredRecord] = []
        if report.quality is DataQuality.BLOCKED:
            with self._lock:
                self._stats["blocked_skips"] += 1
            return fired
        fields = _tick_fields(tick)
        for job in self._iter_jobs(tick.symbol, tick.timeframe):
            rec = self._evaluate(job, tick, fields, report, source)
            if rec is not None:
                fired.append(rec)
        return fired

    def _scan_market(self, event: DataEvent) -> List[FiredRecord]:
        report = self.gate.explain(None, now=event.ts)
        fired: List[FiredRecord] = []
        if report.quality is DataQuality.BLOCKED:
            with self._lock:
                self._stats["blocked_skips"] += 1
            return fired
        with self._lock:
            jobs = list(self._market_jobs.values())
        for job in jobs:
            rec = self._evaluate_market(job, event, report)
            if rec is not None:
                fired.append(rec)
        return fired

    def _scan_fallback(self) -> List[FiredRecord]:
        """兜底唤醒：从 tick_provider（DB 真源）对账，走同一管线。"""
        if self.tick_provider is None:
            return []
        fired: List[FiredRecord] = []
        with self._lock:
            keys = list(self._buckets.keys())
        for symbol, timeframe in keys:
            tick = self.tick_provider(symbol, timeframe)
            if tick is not None:
                fired.extend(self._scan_tick(tick, TriggerSource.DATA_EVENT))
        return fired

    def _evaluate(self, job: CompiledJob, tick: TickContext, fields: Dict[str, Any],
                  report, source: TriggerSource) -> Optional[FiredRecord]:
        with self._lock:
            self._stats["evaluated"] += 1
        # 粗筛（便宜，必要条件；字段缺失放行）
        if not job.might_match(fields):
            # 粗筛拒绝 = 必要条件确定不满足 = 条件确定为 FALSE（不是 UNDECIDABLE）：
            # edge 的复位必须能看见这个 FALSE，否则 fired 位永远清不掉、触发器哑火
            with self._lock:
                self._stats["coarse_rejects"] += 1
            if job.trigger_mode is TriggerMode.EDGE:
                self.state_store.save("edge:%s:%s" % (job.job_id, tick.symbol), {"fired": False})
                with self._lock:
                    self._state_keys.setdefault(job.job_id, set()).add(
                        "edge:%s:%s" % (job.job_id, tick.symbol))
            return None
        env = self._build_env(job, tick)
        results = []
        snapshot_vals: Dict[str, Any] = {"fields": dict(fields)}
        for label, expr in (("trigger", job.trigger_expr), ("condition", job.condition_expr)):
            if expr is None:
                results.append(EvalResult.TRUE)
                snapshot_vals[label] = {"text": None, "result": "true"}
                continue
            try:
                r = expr.evaluate(env)
            except dsl.ExprEvalError as e:
                with self._lock:
                    self._stats["errors"] += 1
                snapshot_vals[label] = {"text": expr.text, "result": "error", "error": str(e)}
                return None
            results.append(r)
            snapshot_vals[label] = {"text": expr.text, "result": r.value}
        return self._finish(job, results, tick, report, source, snapshot_vals)

    def _evaluate_market(self, job: CompiledJob, event: DataEvent,
                         report) -> Optional[FiredRecord]:
        with self._lock:
            self._stats["evaluated"] += 1
        env = dsl.SimpleEvalEnv(aggregates=dict(event.payload))
        results = []
        snapshot_vals: Dict[str, Any] = {"aggregates": dict(event.payload)}
        for label, expr in (("trigger", job.trigger_expr), ("condition", job.condition_expr)):
            if expr is None:
                results.append(EvalResult.TRUE)
                snapshot_vals[label] = {"text": None, "result": "true"}
                continue
            try:
                r = expr.evaluate(env)
            except dsl.ExprEvalError as e:
                with self._lock:
                    self._stats["errors"] += 1
                return None
            results.append(r)
            snapshot_vals[label] = {"text": expr.text, "result": r.value}
        return self._finish(job, results, None, report, TriggerSource.MARKET_EVENT,
                            snapshot_vals, symbol=None)

    # ── edge/level + confirm + 产出 ──────────────────────────────────

    def _finish(self, job: CompiledJob, results: List[EvalResult],
                tick: Optional[TickContext], report, source: TriggerSource,
                snapshot_vals: Dict[str, Any], symbol: Optional[str] = None) -> Optional[FiredRecord]:
        if symbol is None and tick is not None:
            symbol = tick.symbol
        now = self._now()
        combined = EvalResult.TRUE
        for r in results:
            if r is EvalResult.FALSE:
                combined = EvalResult.FALSE
                break
            if r is EvalResult.UNDECIDABLE:
                combined = EvalResult.UNDECIDABLE

        state_key = "%s:%s" % (job.job_id, symbol or "__market__")
        with self._lock:
            self._state_keys.setdefault(job.job_id, set()).update(
                {"edge:" + state_key, "level:" + state_key})
        if combined is EvalResult.UNDECIDABLE:
            # UNDECIDABLE ≠ False：不触发也不复位（edge 状态保持）
            with self._lock:
                self._stats["undecidable"] += 1
            return None

        if combined is EvalResult.FALSE:
            with self._lock:
                self._stats["false"] += 1
            if job.trigger_mode is TriggerMode.EDGE:
                self.state_store.save("edge:" + state_key, {"fired": False})
            return None

        # ── 命中：edge/level 闸 ──────────────────────────────────────
        if job.trigger_mode is TriggerMode.EDGE:
            st = self.state_store.load("edge:" + state_key) or {}
            if st.get("fired"):
                return None                     # 已触发，等复位
            self.state_store.save("edge:" + state_key, {"fired": True})
        else:
            st = self.state_store.load("level:" + state_key) or {}
            last = st.get("last_fire")
            if last is not None:
                last_ts = datetime.fromisoformat(last) if isinstance(last, str) else last
                if (now - last_ts).total_seconds() < job.remind_interval_sec:
                    return None
            self.state_store.save("level:" + state_key,
                                  {"last_fire": now.isoformat()})

        # ── confirm 两态（§4）────────────────────────────────────────
        bar_finalized = True if tick is None else bool(tick.extra.get("bar_finalized", False))
        confirm_state = "confirmed"
        if job.confirm is ConfirmMode.BAR_CLOSE and not bar_finalized:
            confirm_state = "pre_alert"
        snapshot_vals.update({
            "bar_finalized": bar_finalized,
            "trigger_mode": job.trigger_mode.value,
            "quality_reasons": list(report.reasons),
        })
        ctx = TriggerContext(
            job=self._jobs.get(job.job_id) or _synthesize_job(job),
            source=source,
            fired_at=now,
            ticks=(tick,) if tick is not None else (),
            confirm_state=confirm_state,
            data_quality=report.quality,
            eval_snapshot=snapshot_vals,
        )
        rec = FiredRecord(
            job_id=job.job_id, symbol=symbol, fired_at=now,
            confirm_state=confirm_state, data_quality=report.quality,
            source=source, ctx=ctx,
        )
        with self._lock:
            self._stats["fired"] += 1
            if confirm_state == "pre_alert":
                self._stats["pre_alerts"] += 1
            if report.quality is DataQuality.DEGRADED:
                self._stats["degraded_fires"] += 1
            if source is TriggerSource.MARKET_EVENT:
                self._stats["market_fired"] += 1
        self._deliver(rec)
        return rec

    def _deliver(self, rec: FiredRecord) -> None:
        """交给执行管线（duck-typing：components.get_fire_function，A 工作流）。"""
        fn = self._resolve_fire_fn()
        if fn is None:
            with self._lock:
                self._stats["fire_unavailable"] += 1
            rec.detail = "fire_fn_unavailable"
            return
        try:
            fn(rec.ctx)
            rec.delivered = True
        except Exception as e:
            with self._lock:
                self._stats["errors"] += 1
            rec.detail = "fire_error:%s" % e

    def _resolve_fire_fn(self) -> Optional[FireFn]:
        if self._fire_fn is not None:
            return self._fire_fn
        try:
            from app.tasks import components   # A 工作流的注册中心（未就绪则 None）
            getter = getattr(components, "get_fire_function", None)
            if callable(getter):
                fn = getter()
                if callable(fn):
                    return fn
        except Exception:
            pass
        return None

    def _build_env(self, job: CompiledJob, tick: TickContext) -> dsl.SimpleEvalEnv:
        statuses = _tick_statuses(tick)
        ind = self.indicators
        field_fn = None
        bars = ind.bars(tick.symbol, tick.timeframe)

        def _history(name: str, off: int):
            idx = len(bars) - 1 - off
            if 0 <= idx < len(bars):
                return bars[idx].field(name)
            return None

        field_fn = _history if bars else None
        return dsl.SimpleEvalEnv(
            fields=_tick_fields(tick),
            statuses=statuses,
            indicator_fn=ind.binder(tick.symbol, tick.timeframe) if ind else None,
            field_fn=field_fn,
            aggregates=None,
        )

    # ── 观测 ──────────────────────────────────────────────────────────

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            out = dict(self._stats)
        out["bus"] = self.bus.stats()
        return out


# ═══════════════════════════════════════════════════════════════
#  小工具
# ═══════════════════════════════════════════════════════════════

_TICK_FIELDS = ("price", "open", "high", "low", "close", "volume", "amount", "pct_chg")
_STATUS_KEYS = {"st": "st", "zt": "zt", "dt": "dt", "suspended": "suspended",
                "涨停": "zt", "跌停": "dt", "停牌": "suspended"}


def _tick_fields(tick: TickContext) -> Dict[str, Any]:
    out = {}
    for f in _TICK_FIELDS:
        v = getattr(tick, f, None)
        if v is not None:
            out[f] = v
    if "close" not in out and "price" in out:
        out["close"] = out["price"]
    return out


def _tick_statuses(tick: TickContext) -> Dict[str, Any]:
    """状态词：tick.extra 的 status 列表或独立 flag。未知=None（→ UNDECIDABLE）。"""
    out: Dict[str, Any] = {"st": None, "zt": None, "dt": None, "suspended": None}
    extra = tick.extra or {}
    for k, v in extra.items():
        key = _STATUS_KEYS.get(str(k).strip().lower())
        if key is not None and isinstance(v, bool):
            out[key] = v
    statuses = extra.get("status")
    if isinstance(statuses, (list, tuple, set)):
        known = {str(s).strip().lower() for s in statuses}
        for raw, key in _STATUS_KEYS.items():
            out[key] = raw in known or key in known
    return out


def _synthesize_job(compiled: CompiledJob) -> Job:
    """缺 types.Job 时合成占位（仅供测试/条件预览；执行管线必须用真 Job）。"""
    spec = TriggerSpec(
        schema_version=1,
        symbols=tuple(sorted(compiled.symbols)),
        timeframe=compiled.timeframe,
        expr=compiled.trigger_expr.text if compiled.trigger_expr else None,
        trigger_mode=compiled.trigger_mode,
        remind_interval_sec=compiled.remind_interval_sec,
        confirm=compiled.confirm,
        priority=compiled.priority,
    )
    return Job(id=compiled.job_id, name=compiled.name, trigger_spec=spec, actions=[],
               one_shot=compiled.one_shot)


# ── 默认单例（适配器/worker 的公共入口，懒创建）──────────────────────
_default_scanner: Optional[ConditionScanner] = None
_default_lock = threading.Lock()


def get_default_scanner() -> ConditionScanner:
    """进程内默认扫描器单例（§13.2#8 条件扫描器单实例化）。"""
    global _default_scanner
    with _default_lock:
        if _default_scanner is None:
            _default_scanner = ConditionScanner()
        return _default_scanner
