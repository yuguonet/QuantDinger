# -*- coding: utf-8 -*-
"""
agent_trigger.py — Agent 型触发适配器（多形态任务调度 §6 适配器 / §13.1#3 防回环）

作用：监听「分析结果链」的完成事件（结论/置信度），按 trigger_spec.agent_filter
     匹配后产出 TriggerContext（source=AGENT_EVENT），交调度核统一执行管线
     （设计 §6：命中 → 走 worker._run_job，claim/runs/风控照旧）。

设计：
  · **事件只是唤醒，状态真源在 DB**（设计 §13.5#15）：notify() 只是唤醒提示；
    有连接工厂时一律**读表对账**（qd_agent_claims ∪ qd_agent_decisions）取最新
    状态再求值，丢事件 = 晚一拍被 sweep() 兜底唤醒，不漏判。无 DB 环境退化为
    按事件载荷求值（降级模式，留痕 source=event_payload）。
  · 结论字段口径（只读参考 app/agent/chain/ 的结果表结构，**不 import app.agent**）：
    qd_agent_claims.predicted JSONB 的 `dir`（bullish/bearish/neutral）+ `confidence`
    REAL（可空）。agent_filter 示例：{"conclusion":"看多","min_confidence":0.7}，
    「看多/看涨/偏多」等中文结论词按别名表归一化到 bullish/bearish/neutral。
  · **防回环（§13.1#3）**：每次触发带 parent_run_id 留痕（进 TriggerContext 与
    eval_snapshot）；链深度 > max_chain_depth（默认 2）拒绝触发；事件带 job_id
    指向自身任务时拒绝（禁止 task 动作直接/间接触发自身）。
    深度解析顺序：事件显式 chain_depth > DB 追链（qd_job_runs.eval_trace 里
    集成F 留下的 agent_chain_depth / parent_run_id）> 无 parent=1（根）。
    **深度无法核实时拒绝**（不猜；宁可漏触发也不放回环进执行层）。
  · 数据来源：①事件桥（notify，未来由 chain 完成点/桥接层调用）；②PG 轮询
    （sweep/poll_records，兜底对账，§13.5#15 双通道唤醒）。连接工厂**注入式**
    （参考 scanner.PgStateStore 既有模式；口径为 `with conn_factory() as conn`，
    即 app.utils.db.get_db_connection），无 DB 不炸、只降级。

坑点：
  · qd_agent_claims.confidence **允许 NULL**（chain/claims.py：抽不到一律 None，
    绝不填 0.5）——min_confidence 过滤时 None **不满足**（不猜，不是 0）。
  · TriggerSpec.agent_filter 键白名单外**拒绝武装**（arm 期报 ValueError，
    非法即拒绝，不猜）；filter 结论值与记录结论值都过别名表，双方归一化后比较。
  · worker._run_pipeline 自建 TriggerContext，runs.eval_trace 只留条件求值
    快照 ⇒ parent_run_id 的**行级留痕**目前靠 eval_snapshot + trace_emitter +
    本模块 stats 三处（详见 report_integration_f.md 遗留事项）。
  · worker._run_job 是包内执行入口（下划线名）；A 未暴露公开 fire 入口前，
    默认 fire_fn 借用它（与设计 §6"走调度核统一 _run_job"一致）。

来源：OpenClaw assistant / 集成F / 2026-11-29
"""
from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..types import (
    DataQuality,
    Job,
    TriggerContext,
    TriggerSource,
    TriggerType,
)

logger = logging.getLogger(__name__)

TZ_CN = timezone(timedelta(hours=8))

#: 结论归一化别名（chain/claims.py 的方向词表口径；只读参考，勿 import app.agent）
CONCLUSION_ALIASES: Dict[str, str] = {
    "看多": "bullish", "看涨": "bullish", "偏多": "bullish", "做多": "bullish",
    "走强": "bullish", "强势": "bullish",
    "看空": "bearish", "看跌": "bearish", "偏空": "bearish",
    "走弱": "bearish", "破位": "bearish",
    "中性": "neutral", "震荡": "neutral", "盘整": "neutral", "横盘": "neutral",
    "bullish": "bullish", "bearish": "bearish", "neutral": "neutral",
}

#: agent_filter 允许键（白名单外拒绝，见 arm）
FILTER_KEYS = ("conclusion", "min_confidence", "subject", "claim_type", "horizon")

#: DB 追链的最大跳数（防脏数据死循环；超过即视为无法核实）
_WALK_CAP = 8


def normalize_conclusion(value: Any) -> str:
    """结论词归一化：中文方向词/英文 dir → bullish|bearish|neutral；无法归一时原样返回。"""
    s = str(value or "").strip()
    if not s:
        return ""
    return CONCLUSION_ALIASES.get(s.lower(), s)


def _row_get(row: Any, key: str, idx: int, default: Any = None) -> Any:
    """DB 行取值：兼容 dict 行（RealDictCursor）与 tuple 行。"""
    if isinstance(row, Mapping):
        return row.get(key, default)
    try:
        return row[idx]
    except (IndexError, TypeError, KeyError):
        return default


def _to_float(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


def match_filter(flt: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    """agent_filter ↔ 结论记录 匹配（全键 AND）。

    · conclusion：str 或 list；两侧均过 CONCLUSION_ALIASES 归一化后比较，
      归一化失败则大小写不敏感的精确比较。
    · min_confidence：记录 confidence 必须是数值且 >= 阈值——**None 不满足**
      （chain 口径：抽不到就是没说，不猜、不当 0）。
    · subject / claim_type / horizon：大小写不敏感精确匹配（可选键）。
    """
    if not flt:
        return True
    if "conclusion" in flt:
        want = flt.get("conclusion")
        want_list = want if isinstance(want, (list, tuple, set)) else [want]
        got = normalize_conclusion(record.get("conclusion"))
        ok = False
        for w in want_list:
            nw = normalize_conclusion(w)
            if got and nw and (got == nw or got.lower() == str(w).strip().lower()):
                ok = True
                break
        if not ok:
            return False
    if "min_confidence" in flt:
        need = _to_float(flt.get("min_confidence"))
        got = _to_float(record.get("confidence"))
        if need is None or got is None or got < need:
            return False
    for key in ("subject", "claim_type", "horizon"):
        if key in flt:
            want = str(flt.get(key) or "").strip().lower()
            got = str(record.get(key) or "").strip().lower()
            if want != got:
                return False
    return True


class AgentTriggerAdapter:
    """Agent 型 TriggerAdapter（契约 E：arm/disarm 幂等）。

    对外入口：
      · notify(event)  —— 事件桥唤醒（§13.5#15：唤醒提示，状态真源在 DB）
      · sweep()        —— 兜底对账（读 qd_agent_claims/decisions 新行）
      · poll_records() —— 只读取结论记录（dry-run 回放复用）
    """

    def __init__(self, *,
                 conn_factory: Optional[Callable[[], Any]] = None,
                 fire_fn: Optional[Callable[[TriggerContext], Any]] = None,
                 now_fn: Optional[Callable[[], datetime]] = None,
                 job_lookup: Optional[Callable[[int], Optional[Mapping[str, Any]]]] = None,
                 max_chain_depth: int = 2,
                 seen_cap: int = 4096,
                 lookback_sec: int = 600,
                 trace_emitter: Optional[Callable[..., Any]] = None):
        self._conn_factory = conn_factory
        self._fire_fn = fire_fn
        self._now = now_fn or (lambda: datetime.now(TZ_CN))
        self._job_lookup = job_lookup
        self.max_chain_depth = int(max_chain_depth)
        self._seen_cap = int(seen_cap)
        self._lookback_sec = int(lookback_sec)
        self._trace_emitter = trace_emitter
        self._lock = threading.Lock()
        self._jobs: Dict[int, Job] = {}
        self._seen: "OrderedDict[str, bool]" = OrderedDict()
        self._hints: Dict[str, Dict[str, Any]] = {}     # event_id → parent_run_id/chain_depth/job_id
        self._since: Optional[datetime] = None
        self._stats = {
            "wakes": 0, "events": 0, "matched": 0, "fired": 0,
            "loop_rejected": 0, "self_rejected": 0, "depth_unresolved": 0,
            "duplicates": 0, "fire_unavailable": 0, "fire_errors": 0,
            "db_reads": 0, "no_db": 0, "job_dropped": 0,
        }

    def set_conn_factory(self, conn_factory: Callable[[], Any]) -> None:
        """注入连接工厂（启动期装配用；口径 `with conn_factory() as conn`）。"""
        self._conn_factory = conn_factory

    # ── TriggerAdapter 协议 ────────────────────────────────────────

    def arm(self, job: Job) -> None:
        """武装（幂等）。job 形态必须是 agent 型，agent_filter 键须在白名单内。"""
        spec = job.trigger_spec
        if spec.type is not TriggerType.AGENT:
            raise ValueError(
                f"AgentTriggerAdapter 只接 agent 型触发，收到 {spec.type.value!r} (job={job.id})")
        flt = spec.agent_filter
        if not isinstance(flt, dict) or not flt:
            raise ValueError(f"agent 型必须提供非空 agent_filter 对象 (job={job.id})")
        unknown = set(flt) - set(FILTER_KEYS)
        if unknown:
            raise ValueError(
                f"agent_filter 含未知键 {sorted(unknown)}（可用: {list(FILTER_KEYS)}，"
                f"非法即拒绝）(job={job.id})")
        with self._lock:
            self._jobs[job.id] = job
        logger.info("[AgentTrigger] 武装 job=%s name=%r filter=%s", job.id, job.name, flt)

    def disarm(self, job_id: int) -> None:
        """撤武装（幂等）。"""
        with self._lock:
            self._jobs.pop(job_id, None)

    def armed_ids(self) -> List[int]:
        with self._lock:
            return sorted(self._jobs)

    # ── 事件入口 ──────────────────────────────────────────────────

    def notify(self, event: Optional[Mapping[str, Any]] = None) -> List[TriggerContext]:
        """事件桥唤醒入口。§13.5#15：事件只是唤醒提示，状态真源在 DB。

        · 有连接工厂：忽略载荷状态，读表对账求值；载荷只带 parent_run_id/
          chain_depth/job_id 元数据（按 event_id/claim_id 对齐 enrich）。
        · 无连接工厂：退化为按载荷求值（降级模式）。
        """
        with self._lock:
            self._stats["wakes"] += 1
        if event:
            ev = self._normalize(event)
            if ev.get("event_id"):
                with self._lock:
                    self._hints.setdefault(str(ev["event_id"]), {
                        k: ev.get(k) for k in ("parent_run_id", "chain_depth", "job_id")
                    })
        if self._conn_factory is not None:
            return self.sweep()
        if not event:
            return []
        with self._lock:
            self._stats["no_db"] += 1
        return self._process([self._normalize(event)], source_hint="event_payload")

    def sweep(self) -> List[TriggerContext]:
        """兜底对账：读 DB 真源新增结论记录并求值（事件丢了也醒来读表，不漏判）。"""
        with self._lock:
            self._stats["wakes"] += 1
        recs = self.poll_records()
        return self._process(recs, source_hint="db")

    # ── DB 真源读取（注入连接工厂；无 DB 返回空）──────────────────

    def poll_records(self, since: Optional[datetime] = None,
                     limit: int = 200) -> List[Dict[str, Any]]:
        """读 qd_agent_claims（join qd_agent_decisions）的结论记录。

        结论字段：predicted->>'dir'（bullish/bearish/neutral，chain/claims.py 口径）
        或 predicted->>'conclusion'；confidence 为 REAL 可空。
        """
        if self._conn_factory is None:
            return []
        if since is None:
            since = self._since
        if since is None:
            since = self._now() - timedelta(seconds=self._lookback_sec)
        sql = (
            "SELECT c.id AS claim_id, c.decision_id, c.claim_type, c.subject,"
            "       c.horizon, c.predicted, c.confidence, c.created_at"
            "  FROM qd_agent_claims c"
            "  JOIN qd_agent_decisions d ON d.id = c.decision_id"
            " WHERE c.created_at > %s"
            " ORDER BY c.created_at ASC"
            " LIMIT %s"
        )
        try:
            with self._conn_factory() as conn:
                cur = conn.cursor()
                cur.execute(sql, (since, int(limit)))
                rows = cur.fetchall()
                if hasattr(cur, "close"):
                    cur.close()
        except Exception as e:                                  # noqa: BLE001
            logger.warning("[AgentTrigger] 读结论表失败(按无新增处理): %s: %s",
                           type(e).__name__, e)
            return []
        out: List[Dict[str, Any]] = []
        max_ts = since
        for row in rows or []:
            rec = self._row_to_record(row)
            if not rec:
                continue
            out.append(rec)
            ts = rec.get("ts")
            if isinstance(ts, datetime) and ts > max_ts:
                max_ts = ts
        with self._lock:
            self._stats["db_reads"] += 1
            # 重叠 1s 防同刻多行漏读（created_at 精度内），宁可重复（seen 去重）不漏
            self._since = max_ts - timedelta(seconds=1)
        return out

    def _row_to_record(self, row: Any) -> Optional[Dict[str, Any]]:
        predicted = _row_get(row, "predicted", 5, {}) or {}
        if isinstance(predicted, str):
            try:
                predicted = json.loads(predicted)
            except Exception:                                  # noqa: BLE001
                predicted = {}
        conclusion = ""
        if isinstance(predicted, Mapping):
            conclusion = predicted.get("dir") or predicted.get("conclusion") or ""
        claim_id = _row_get(row, "claim_id", 0)
        ts = _row_get(row, "created_at", 7)
        if not isinstance(ts, datetime):
            try:
                ts = datetime.fromisoformat(str(ts))
            except Exception:                                  # noqa: BLE001
                ts = self._now()
        return {
            "event_id": f"claim:{claim_id}",
            "claim_id": claim_id,
            "decision_id": _row_get(row, "decision_id", 1),
            "claim_type": _row_get(row, "claim_type", 2),
            "subject": _row_get(row, "subject", 3),
            "horizon": _row_get(row, "horizon", 4),
            "conclusion": conclusion,
            "confidence": _to_float(_row_get(row, "confidence", 6)),
            "ts": ts,
        }

    def _normalize(self, event: Mapping[str, Any]) -> Dict[str, Any]:
        """事件载荷 → 统一结论记录（事件桥口径；缺 event_id 时合成，不猜语义）。"""
        ev = dict(event or {})
        ts = ev.get("ts") or ev.get("created_at")
        if not isinstance(ts, datetime):
            try:
                ts = datetime.fromisoformat(str(ts)) if ts else self._now()
            except Exception:                                  # noqa: BLE001
                ts = self._now()
        event_id = ev.get("event_id") or ev.get("claim_id")
        return {
            "event_id": str(event_id) if event_id is not None else f"synth:{id(ev)}:{ts.isoformat()}",
            "claim_id": ev.get("claim_id"),
            "decision_id": ev.get("decision_id"),
            "claim_type": ev.get("claim_type"),
            "subject": ev.get("subject"),
            "horizon": ev.get("horizon"),
            "conclusion": ev.get("conclusion") or ev.get("dir") or "",
            "confidence": _to_float(ev.get("confidence")),
            "ts": ts,
            "parent_run_id": ev.get("parent_run_id"),
            "chain_depth": ev.get("chain_depth"),
            "job_id": ev.get("job_id"),
        }

    # ── 求值 → 触发 ──────────────────────────────────────────────

    def _process(self, recs: Sequence[Mapping[str, Any]],
                 source_hint: str = "") -> List[TriggerContext]:
        fired: List[TriggerContext] = []
        with self._lock:
            self._stats["events"] += len(recs)
            jobs = dict(self._jobs)
        for raw in recs:
            rec = dict(raw)
            # 事件桥元数据 enrich（§13.5#15：状态读 DB，parent/深度元数据随唤醒提示来）
            hint = self._hints.pop(str(rec.get("event_id")), None) or {}
            for k in ("parent_run_id", "chain_depth", "job_id"):
                if rec.get(k) is None:
                    rec[k] = hint.get(k)
            eid = str(rec.get("event_id"))
            with self._lock:
                if eid in self._seen:
                    self._stats["duplicates"] += 1
                    continue
                self._seen[eid] = True
                while len(self._seen) > self._seen_cap:
                    self._seen.popitem(last=False)
            for job_id in sorted(jobs):
                job = jobs[job_id]
                if not match_filter(job.trigger_spec.agent_filter or {}, rec):
                    continue
                with self._lock:
                    self._stats["matched"] += 1
                # 防回环①：禁止 task 动作直接/间接触发自身（§13.1#3）
                if rec.get("job_id") is not None and int(rec["job_id"]) == int(job_id):
                    with self._lock:
                        self._stats["self_rejected"] += 1
                    self._trace("agent_trigger.self_loop_rejected",
                                job_id=job_id, event_id=eid)
                    continue
                # 防回环②：链深度上限（§13.1#3）；无法核实→拒绝（不猜）
                depth, depth_src = self._event_depth(rec)
                if depth is None:
                    with self._lock:
                        self._stats["depth_unresolved"] += 1
                    self._trace("agent_trigger.depth_unresolved",
                                job_id=job_id, event_id=eid,
                                parent_run_id=rec.get("parent_run_id"))
                    continue
                if depth > self.max_chain_depth:
                    with self._lock:
                        self._stats["loop_rejected"] += 1
                    self._trace("agent_trigger.loop_rejected",
                                job_id=job_id, event_id=eid,
                                chain_depth=depth, max=self.max_chain_depth)
                    continue
                ctx = self._build_ctx(job, rec, depth, depth_src, source_hint)
                self._fire(job, ctx)
                fired.append(ctx)
        return fired

    def _build_ctx(self, job: Job, rec: Mapping[str, Any], depth: int,
                   depth_src: str, source_hint: str) -> TriggerContext:
        parent_run_id = rec.get("parent_run_id")
        try:
            parent_run_id = int(parent_run_id) if parent_run_id is not None else None
        except (TypeError, ValueError):
            parent_run_id = None
        snapshot = {
            "agent_event": {
                "event_id": rec.get("event_id"),
                "claim_id": rec.get("claim_id"),
                "decision_id": rec.get("decision_id"),
                "conclusion": rec.get("conclusion"),
                "confidence": rec.get("confidence"),
                "subject": rec.get("subject"),
                "horizon": rec.get("horizon"),
                "ts": rec.get("ts").isoformat() if isinstance(rec.get("ts"), datetime) else rec.get("ts"),
            },
            # §13.1#3 留痕：链深度与 parent_run_id（worker 落 runs.eval_trace 的来源）
            "agent_chain_depth": depth,
            "agent_chain_depth_source": depth_src,
            "parent_run_id": parent_run_id,
            "trigger_source_hint": source_hint,
        }
        return TriggerContext(
            job=job,
            source=TriggerSource.AGENT_EVENT,
            fired_at=self._now(),
            ticks=(),
            confirm_state="confirmed",
            data_quality=DataQuality.CONFIRMED,
            eval_snapshot=snapshot,
            parent_run_id=parent_run_id,
        )

    def _event_depth(self, rec: Mapping[str, Any]) -> Tuple[Optional[int], str]:
        """链深度解析：事件 chain_depth > DB 追链 > 根=1；无法核实 → (None, ...)。

        深度语义：1=根分析结果（非任务链产出）；parent_run_id 指向的任务 run 若
        留痕 agent_chain_depth=d，则本事件深度 = d+1（任务→agent→任务多跳一层）。
        """
        parent_run_id = rec.get("parent_run_id")
        try:
            parent_run_id = int(parent_run_id) if parent_run_id is not None else None
        except (TypeError, ValueError):
            parent_run_id = None
        given = rec.get("chain_depth")
        floor = 2 if parent_run_id is not None else 1
        if given is not None:
            try:
                return max(int(given), floor), "event"
            except (TypeError, ValueError):
                pass
        if parent_run_id is None:
            return 1, "root"
        if self._conn_factory is None:
            return None, "no_db"
        # DB 追链：qd_job_runs.eval_trace（集成F 在 TriggerContext.eval_snapshot 留的
        # agent_chain_depth / parent_run_id，经 worker._record_run 落 eval_trace）
        hops = 0
        cur: Optional[int] = parent_run_id
        seen: set = set()
        while cur is not None and cur not in seen and hops < _WALK_CAP:
            seen.add(cur)
            row = self._fetch_run_trace(cur)
            if not row:
                return None, "parent_run_unresolved"
            if row.get("agent_chain_depth") is not None:
                try:
                    return int(row["agent_chain_depth"]) + hops + 1, "db"
                except (TypeError, ValueError):
                    return None, "parent_run_unresolved"
            nxt = row.get("parent_run_id")
            try:
                cur = int(nxt) if nxt is not None else None
            except (TypeError, ValueError):
                cur = None
            hops += 1
        return None, "walk_exhausted"

    def _fetch_run_trace(self, run_id: int) -> Optional[Dict[str, Any]]:
        """读 qd_job_runs.eval_trace → {agent_chain_depth, parent_run_id}。"""
        if self._conn_factory is None:
            return None
        sql = ("SELECT eval_trace FROM qd_job_runs WHERE id = %s")
        try:
            with self._conn_factory() as conn:
                cur = conn.cursor()
                cur.execute(sql, (int(run_id),))
                row = cur.fetchone()
                if hasattr(cur, "close"):
                    cur.close()
        except Exception as e:                                  # noqa: BLE001
            logger.debug("[AgentTrigger] 追链读 runs 失败 run=%s: %s", run_id, e)
            return None
        if not row:
            return None
        trace = _row_get(row, "eval_trace", 0, {}) or {}
        if isinstance(trace, str):
            try:
                trace = json.loads(trace)
            except Exception:                                  # noqa: BLE001
                return None
        if not isinstance(trace, Mapping):
            return None
        out: Dict[str, Any] = {}
        agent = trace.get("agent_chain_depth")
        parent = trace.get("parent_run_id")
        if agent is None and isinstance(trace.get("agent_event"), Mapping):
            # 兼容整份 eval_snapshot 形态
            agent = trace.get("agent_chain_depth")
        out["agent_chain_depth"] = agent
        out["parent_run_id"] = parent
        return out

    # ── 执行管线交接 ────────────────────────────────────────────

    def _fire(self, job: Job, ctx: TriggerContext) -> None:
        fn = self._fire_fn or self._resolve_fire_fn()
        if fn is None:
            with self._lock:
                self._stats["fire_unavailable"] += 1
            self._trace("agent_trigger.fire_unavailable", job_id=job.id)
            return
        self._trace("agent_trigger.fire", job_id=job.id,
                    parent_run_id=ctx.parent_run_id,
                    chain_depth=ctx.eval_snapshot.get("agent_chain_depth"),
                    event_id=ctx.eval_snapshot.get("agent_event", {}).get("event_id"))
        try:
            fn(ctx)
            with self._lock:
                self._stats["fired"] += 1
        except Exception as e:                                  # noqa: BLE001
            with self._lock:
                self._stats["fire_errors"] += 1
            logger.error("[AgentTrigger] 触发执行失败 job=%s: %s", job.id, e)
            self._trace("agent_trigger.fire_error", job_id=job.id, error=str(e))

    def _resolve_fire_fn(self) -> Optional[Callable[[TriggerContext], Any]]:
        """执行管线入口：components.get_fire_function()（duck-typing，与 scanner 同）
        缺失时回退 worker._run_job（设计 §6"命中 → 走调度核统一 _run_job"）。"""
        try:
            from .. import components
            getter = getattr(components, "get_fire_function", None)
            if callable(getter):
                fn = getter()
                if callable(fn):
                    return fn
        except Exception:                                      # noqa: BLE001
            pass
        return self._default_fire

    def _default_fire(self, ctx: TriggerContext) -> Any:
        """默认执行入口：worker._run_job（claim/runs/风控照旧）。

        触发前核对任务仍在且启用（worker._unschedule_aps 只撤 'market' 适配器，
        本适配器 disarm 不会被禁用路径自动调用——见 report 遗留事项）。
        """
        from .. import registry, worker
        job_id = ctx.job.id
        row = None
        if self._job_lookup is not None:
            row = self._job_lookup(job_id)
        else:
            row = registry.get_job_row(job_id)
        if not row or not row.get("enabled"):
            with self._lock:
                self._stats["job_dropped"] += 1
            self.disarm(job_id)
            return None
        run = getattr(worker, "_run_job", None)   # 包内执行入口（A 未暴露公开 fire 前借用）
        if not callable(run):
            raise RuntimeError("worker._run_job 不可用（执行机未就绪）")
        return run(row, trigger_source=TriggerSource.AGENT_EVENT.value,
                   fire_time=ctx.fired_at)

    # ── 观测 ────────────────────────────────────────────────────

    def _trace(self, event: str, **fields: Any) -> None:
        fn = self._trace_emitter
        if fn is None:
            try:
                from .. import components
                fn = components.get_trace_emitter()
            except Exception:                                  # noqa: BLE001
                fn = None
        if fn is None:
            return
        try:
            fn(event, **fields)
        except Exception:                                      # noqa: BLE001
            pass

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            out = dict(self._stats)
            out["armed_jobs"] = len(self._jobs)
            out["seen"] = len(self._seen)
            out["pending_hints"] = len(self._hints)
            out["since"] = self._since.isoformat() if self._since else None
        return out


# ── 进程内单例（与 scanner.get_default_scanner 同款）───────────────────

_default_adapter: Optional[AgentTriggerAdapter] = None
_default_lock = threading.Lock()


def get_default_agent_trigger() -> AgentTriggerAdapter:
    """进程内单例（§13.2#8 同源思路）。无 DB 环境可直接使用（降级模式）。"""
    global _default_adapter
    with _default_lock:
        if _default_adapter is None:
            _default_adapter = AgentTriggerAdapter()
        return _default_adapter
