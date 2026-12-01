# -*- coding: utf-8 -*-
"""
registry.py — 任务注册表：qd_jobs / qd_job_runs CRUD + trigger_spec 校验 + NL 解析

作用：多形态任务调度的**唯一写入口**（REST routes 与 Agent 工具共用）。自
     `app/agent/cron/cron_tools.py` 演进而来（NL 时间解析保留并修缺陷），存储
     泛化为 qd_jobs（契约 B/D schema）；执行由 app/tasks/worker.py 完成。

关键设计 / 坑点（编号见 cron模块缺陷审计_20261128.md）：
  ★ M1 「指定日期丢年份」根治：一次性任务不再拍扁成 `分 时 日 月 *` 的年份
    无关 cron（旧实现 2026-07-20 的任务会排到 2027 年才触发、>1 年的日期提前
    触发），而是落 trigger_spec {"type":"once","at":"YYYY-MM-DD HH:MM"}——年份
    天然保留；validate_trigger_spec 再强制「严格在未来且 ≤365 天」（契约 B）。
  ★ M2 非法时间输入不再抛 ValueError 穿透工具层：`14:65`、`99:99`、
    `tomorrow 25:00`、`每0分钟` 全部走结构化 {"error": ...} 返回。
  ★ L7 guard fail-closed：guards 校验自身失败（import/DB 计数异常）一律拒绝
    创建并返回错误字符串——与 REST 侧口径一致，不再「校验挂了就放行」。
  ★ L9 阈值必须 math.isfinite（nan/inf 拒绝）——NaN 比较恒 False 会让告警
    永不触发且永不报错。
  · trigger_spec 校验（契约 B）：type ∈ cron|interval|once|price|indicator|
    agent|event；cron 过 guards（含周字段 7=周日归一化、整体拒绝语义）；
    interval ≥300s（F6 防线同口径）；once 严格未来且 ≤365 天；非法**拒绝不
    假调度**。
  · 依赖铁律：不 import app.agent / app.services。function 任务的函数路径用
    components.resolve_callable 动态加载校验（热插拔）。
  · dry_run 只留接口：条件历史回放由 B 工作流实现并经 components.set_dry_run_hook
    注入，本模块负责 spec 校验与信封。

来源：OpenClaw assistant / 后端A·多形态任务调度 P0 / 2026-11-28
（迁自 app/agent/cron/cron_tools.py，原 Agent 工具面一系）
"""
from __future__ import annotations

import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from . import components
from . import guards
from . import scheduler as _sched

logger = logging.getLogger(__name__)

TZ_CN = timezone(timedelta(hours=8))

#: once 型最大提前量（契约 B：≤365 天）
ONCE_MAX_AHEAD_DAYS = 365
#: 合法动作类型（契约 G）
ACTION_TYPES = ("alert", "agent_prompt", "prompt", "function", "trade")
#: 合法触发形态（契约 B）
TRIGGER_TYPES = ("cron", "interval", "once", "price", "indicator", "agent", "event")
#: price 型比较运算符
_OPS = (">", ">=", "<", "<=", "==", "!=")


# ═══════════════════════════════════════════════════════════════
#  自然语言时间解析（保留旧工具面；★ M1/M2 修复点）
# ═══════════════════════════════════════════════════════════════


def parse_at_datetime(v) -> Optional[datetime]:
    """`YYYY-MM-DD HH:MM[:SS]`（或 ISO T 分隔）→ aware datetime（CST）。"""
    if isinstance(v, datetime):
        return v.replace(tzinfo=TZ_CN) if v.tzinfo is None else v
    if not isinstance(v, str) or not v.strip():
        return None
    s = v.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=TZ_CN)
        except ValueError:
            continue
    return None


def _hm_ok(h: str, mi: str) -> bool:
    """★ M2：正则只约束形状不约束取值，时/分越界一律拒绝（不抛 ValueError）。"""
    try:
        h_i, m_i = int(h), int(mi)
    except ValueError:
        return False
    return 0 <= h_i <= 23 and 0 <= m_i <= 59


def _parse_at_time(at: str) -> Tuple[Optional[dict], bool]:
    """解析自然语言时间描述 → (trigger_spec 片段, one_shot)。无法解析返回 (None, False)。

    支持格式：
      - "14:45"           → 今天 14:45（已过则明天）【once，含年份，★ M1】
      - "tomorrow 09:25"  → 明天 09:25【once】
      - "2026-07-20 09:25"→ 指定日期时间【once，年份保留，★ M1】
      - "每天 9:00"       → {"type":"cron","cron":"0 9 * * *"}
      - "每周一 9:00"     → {"type":"cron","cron":"0 9 * * 1"}
      - "每月1号 9:00"    → {"type":"cron","cron":"0 9 1 * *"}
      - "开盘期间,每5分钟"→ 交易时段拆段 cron（step≥1，★ M2 拒绝每0分钟）

    ★ M1：指定日期/时刻一律落 once（完整 ISO 时间），不再生成年份无关的 cron
      表达式——旧实现在目标日已过时静默排到次年、>1 年时提前一年触发。
    ★ M2：时/分越界（14:65、25:00）、step<1（每0分钟）返回 (None, False) 走
      统一错误路径，绝不把 ValueError 抛给调用方。
    """
    at = (at or "").strip()
    now = datetime.now(TZ_CN)

    def _once(dt: datetime) -> Tuple[Optional[dict], bool]:
        return {"type": "once",
                "at": dt.strftime("%Y-%m-%d %H:%M")}, True

    # 明天 HH:MM
    m = re.match(r'tomorrow\s+(\d{1,2}):(\d{2})', at, re.I)
    if m:
        if not _hm_ok(m.group(1), m.group(2)):
            return None, False
        h, mi = int(m.group(1)), int(m.group(2))
        target = (now + timedelta(days=1)).replace(hour=h, minute=mi, second=0, microsecond=0)
        return _once(target)

    # 指定日期时间 YYYY-MM-DD HH:MM（★ M1：年份保留在 at 里）
    m = re.match(r'(\d{4})-(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})', at)
    if m:
        if not _hm_ok(m.group(4), m.group(5)):
            return None, False
        try:
            target = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                              int(m.group(4)), int(m.group(5)), tzinfo=TZ_CN)
        except ValueError:                     # 2/30 之类的非法日期
            return None, False
        return _once(target)

    # 今天/明天 HH:MM（纯时间）
    m = re.match(r'(\d{1,2}):(\d{2})$', at)
    if m:
        if not _hm_ok(m.group(1), m.group(2)):
            return None, False
        h, mi = int(m.group(1)), int(m.group(2))
        target = now.replace(hour=h, minute=mi, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return _once(target)

    # 每天 HH:MM
    m = re.match(r'每天\s*(\d{1,2}):(\d{2})', at)
    if m:
        if not _hm_ok(m.group(1), m.group(2)):
            return None, False
        return {"type": "cron", "cron": f"{int(m.group(2))} {int(m.group(1))} * * *"}, False

    # 每周X HH:MM
    _wday_map = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 0, "天": 0}
    m = re.match(r'每(?:星期|周)([一二三四五六日天])\s*(\d{1,2}):(\d{2})', at)
    if m:
        if not _hm_ok(m.group(2), m.group(3)):
            return None, False
        w = _wday_map.get(m.group(1), 0)
        return {"type": "cron",
                "cron": f"{int(m.group(3))} {int(m.group(2))} * * {w}"}, False

    # 每月X号 HH:MM
    m = re.match(r'每月(\d{1,2})[号日]\s*(\d{1,2}):(\d{2})', at)
    if m:
        if not _hm_ok(m.group(2), m.group(3)):
            return None, False
        d = int(m.group(1))
        if not 1 <= d <= 31:
            return None, False
        return {"type": "cron",
                "cron": f"{int(m.group(3))} {int(m.group(2))} {d} * *"}, False

    # 开盘期间/交易时间 + 每N分钟
    m = re.match(r'(?:开盘期间|交易时间|盘中)\s*,?\s*每(\d+)分钟', at)
    if m:
        step = int(m.group(1))
        if step < 1:                            # ★ M2："每0分钟" 的 range step=0 拒绝
            return None, False
        # A股: 9:30-11:30 + 13:00-15:00, 周一到周五；15:00 收盘检查点不漏
        h11 = ",".join(str(mi) for mi in range(0, 31, step))
        expr = (
            f"30-59/{step} 9 * * 1-5|"
            f"*/{step} 10 * * 1-5|"
            f"{h11} 11 * * 1-5|"
            f"*/{step} 13-14 * * 1-5|"
            f"0 15 * * 1-5"
        )
        return {"type": "cron", "cron": expr}, False

    return None, False


# ═══════════════════════════════════════════════════════════════
#  校验（契约 B；非法一律拒绝，不假调度）
# ═══════════════════════════════════════════════════════════════


def _validate_alert_clause(field: str, op: str, value) -> Optional[str]:
    """校验一条告警子句。返回错误描述，合法返回 None。★ L9：拒绝 nan/inf。"""
    from .alert_eval import FIELDS, _OPS

    if field not in FIELDS:
        return f"未知字段 '{field}'（可用: {sorted(FIELDS)}）"
    if op not in _OPS:
        return f"未知运算符 '{op}'（可用: {sorted(_OPS)}）"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return f"阈值必须是数值，收到: {value!r}"
    if not math.isfinite(v):
        return f"阈值必须是有限数值（nan/inf 拒绝），收到: {value!r}"
    return None


def _guard_cron_expr(cron_expr: str) -> Optional[str]:
    """F6 调度滥用防线（表达式校验/最短间隔/任务数上限）。

    ★ L7：fail-closed——guards 校验自身失败（import/DB 计数异常）时返回错误
    字符串拒绝创建，与 REST 侧同口径；不再「校验挂了就放行」。
    """
    if not cron_expr:
        return None
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) AS n FROM qd_jobs")
            r = cur.fetchone()
            exist = int((r.get("n") if isinstance(r, dict) else r[0]) or 0)
    except Exception as e:                          # noqa: BLE001
        return f"guard 任务数查询失败（fail-closed 拒绝创建）: {e}"
    try:
        v = guards.guard_create(cron_expr=cron_expr, existing_count=exist)
    except Exception as e:                          # noqa: BLE001
        return f"guard 校验失败（fail-closed 拒绝创建）: {e}"
    if not v.get("ok"):
        return v.get("error") or "cron guard rejected"
    return None


def validate_trigger_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    """trigger_spec 校验（契约 B）。返回 {ok, error?, spec?}（spec 为归一化结果）。"""
    if not isinstance(spec, dict):
        return {"ok": False, "error": "trigger_spec 必须是对象"}
    spec = dict(spec)
    sv = spec.get("schema_version", 1)
    try:
        sv = int(sv)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"schema_version 非法: {spec.get('schema_version')!r}"}
    if sv != 1:
        # 设计 §13.3#11：版本不匹配拒绝执行并提示迁移，不猜
        return {"ok": False, "error": f"不支持的 trigger_spec schema_version={sv}（当前=1，请迁移）"}
    spec["schema_version"] = 1

    ttype = str(spec.get("type") or "cron")
    if ttype not in TRIGGER_TYPES:
        return {"ok": False, "error": f"type 非法: {ttype!r}（可用: {list(TRIGGER_TYPES)}）"}
    spec["type"] = ttype

    if ttype == "cron":
        cron = (spec.get("cron") or "").strip()
        if not cron:
            return {"ok": False, "error": "cron 型必须提供 cron 表达式"}
        for sub in cron.split("|"):
            if len(sub.strip().split()) != 5:
                return {"ok": False, "error": f"cron 段数错误（需5段）: {sub.strip()!r}"}
            if not guards.parse_cron_fields(sub):
                return {"ok": False,
                        "error": f"cron 字段无法解析（越界/反序/非法值）: {sub.strip()!r}"}
        spec["cron"] = cron
    elif ttype == "interval":
        try:
            sec = int(spec.get("interval_sec"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "interval 型必须提供整数 interval_sec"}
        if sec < guards.MIN_INTERVAL_MINUTES * 60:
            return {"ok": False,
                    "error": f"interval_sec 过密（≥{guards.MIN_INTERVAL_MINUTES * 60}s）"}
        spec["interval_sec"] = sec
    elif ttype == "once":
        at = parse_at_datetime(spec.get("at"))
        if at is None:
            return {"ok": False, "error": "once 型的 at 必须是 YYYY-MM-DD HH:MM"}
        now = datetime.now(TZ_CN)
        if at <= now:
            # ★ M1：旧实现丢年份 ⇒ 错年触发并被消费；现在显式拒绝过去的时刻
            return {"ok": False, "error": f"once 的 at 必须严格在未来（收到 {spec.get('at')}）"}
        if at > now + timedelta(days=ONCE_MAX_AHEAD_DAYS):
            return {"ok": False,
                    "error": f"once 的 at 距今不得超过 {ONCE_MAX_AHEAD_DAYS} 天"
                             "（cron 语义无年份，超期无法可靠表达）"}
        spec["at"] = at.strftime("%Y-%m-%d %H:%M")
    elif ttype == "price":
        if not spec.get("symbols"):
            return {"ok": False, "error": "price 型必须提供 symbols"}
        if spec.get("op") not in _OPS:
            return {"ok": False, "error": f"price 型的 op 非法（可用: {list(_OPS)}）"}
        try:
            val = float(spec.get("value"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "price 型的 value 必须是数值"}
        if not math.isfinite(val):
            return {"ok": False, "error": "price 型的 value 必须是有限数值（nan/inf 拒绝）"}
        spec["value"] = val
    elif ttype == "indicator":
        if not spec.get("symbols"):
            return {"ok": False, "error": "indicator 型必须提供 symbols"}
        if not (spec.get("expr") or "").strip():
            return {"ok": False, "error": "indicator 型必须提供 expr 形态表达式"}
    elif ttype == "event":
        if not (spec.get("event") or "").strip():
            return {"ok": False, "error": "event 型必须提供事件名 event"}
    elif ttype == "agent":
        if not isinstance(spec.get("agent_filter"), dict):
            return {"ok": False, "error": "agent 型必须提供 agent_filter 对象"}

    mode = str(spec.get("trigger_mode") or "edge")
    if mode not in ("edge", "level"):
        return {"ok": False, "error": f"trigger_mode 非法: {mode!r}（edge|level）"}
    spec["trigger_mode"] = mode
    remind = spec.get("remind_interval_sec")
    if remind is not None:
        try:
            remind = int(remind)
        except (TypeError, ValueError):
            return {"ok": False, "error": "remind_interval_sec 必须是整数"}
        if remind < 60:
            return {"ok": False, "error": "remind_interval_sec 过密（≥60s）"}
        spec["remind_interval_sec"] = remind
    confirm = str(spec.get("confirm") or "bar_close")
    if confirm not in ("bar_close", "realtime"):
        return {"ok": False, "error": f"confirm 非法: {confirm!r}（bar_close|realtime）"}
    spec["confirm"] = confirm
    prio = spec.get("priority", 5)
    try:
        prio = int(prio)
    except (TypeError, ValueError):
        return {"ok": False, "error": "priority 必须是 1~9 的整数"}
    if not 1 <= prio <= 9:
        return {"ok": False, "error": "priority 必须是 1~9（1 高 9 低）"}
    spec["priority"] = prio
    return {"ok": True, "spec": spec}


def validate_actions(actions: Any) -> Dict[str, Any]:
    """动作列表校验（契约 G）。返回 {ok, error?, actions?}。"""
    if not isinstance(actions, list) or not actions:
        return {"ok": False, "error": "actions 必须是非空列表"}
    for i, act in enumerate(actions):
        if not isinstance(act, dict):
            return {"ok": False, "error": f"actions[{i}] 必须是对象"}
        atype = str(act.get("type") or "")
        if atype not in ACTION_TYPES:
            return {"ok": False,
                    "error": f"actions[{i}].type 非法: {atype!r}（可用: {list(ACTION_TYPES)}）"}
        if atype in ("agent_prompt", "prompt") and not (act.get("prompt") or "").strip():
            return {"ok": False, "error": f"actions[{i}] agent_prompt 需要 prompt"}
        if atype == "function":
            path = (act.get("function_path") or "").strip()
            if not path:
                return {"ok": False, "error": f"actions[{i}] function 需要 function_path"}
            try:
                components.resolve_callable(path)
            except Exception as e:                  # noqa: BLE001
                return {"ok": False, "error": f"actions[{i}] 函数路径无效: {e}"}
        if atype == "alert":
            ch = act.get("channels")
            if ch is not None and (not isinstance(ch, list) or not all(isinstance(c, str) for c in ch)):
                return {"ok": False, "error": f"actions[{i}] channels 必须是字符串列表"}
        if atype == "trade":
            if act.get("side") not in ("buy", "sell"):
                return {"ok": False, "error": f"actions[{i}] trade 需要 side=buy|sell"}
            if act.get("mode", "paper") not in ("paper", "live"):
                return {"ok": False, "error": f"actions[{i}] trade mode 必须是 paper|live"}
    return {"ok": True, "actions": actions}


# ═══════════════════════════════════════════════════════════════
#  行 ↔ API 形态（响应信封沿用现状口径：cron_expr/mode/prompt/... 旧字段保留）
# ═══════════════════════════════════════════════════════════════


def _actions_of_row(row: dict) -> List[dict]:
    acts = row.get("actions")
    if isinstance(acts, str):
        try:
            acts = json.loads(acts)
        except Exception:                          # noqa: BLE001
            acts = []
    return list(acts or [])


def _spec_of_row(row: dict) -> dict:
    spec = row.get("trigger_spec")
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except Exception:                          # noqa: BLE001
            spec = {}
    return dict(spec or {})


_ACTION_MODE_MAP = {"agent_prompt": "prompt", "prompt": "prompt",
                    "function": "function", "alert": "alert", "trade": "trade"}


def job_row_to_api(row: dict) -> dict:
    """qd_jobs 行 → API 形态（旧字段名保留，前端/工具信封不破；新字段并列给出）。"""
    spec = _spec_of_row(row)
    acts = _actions_of_row(row)
    first = acts[0] if acts else {}
    ftype = str(first.get("type") or "")

    d = {
        "id": row.get("id"),
        "name": row.get("name"),
        "cron_expr": spec.get("cron") or "",
        "at": spec.get("at"),
        "mode": _ACTION_MODE_MAP.get(ftype, ftype or "prompt"),
        "prompt": first.get("prompt") if ftype in ("agent_prompt", "prompt")
                  else first.get("summary"),
        "function_path": first.get("function_path") if ftype == "function" else None,
        "description": row.get("description"),
        "one_shot": row.get("one_shot"),
        "enabled": row.get("enabled"),
        "session_id": row.get("session_id"),
        "misfire_grace_time": row.get("misfire_grace_time"),
        "trading_days_only": row.get("trading_days_only"),
        "timeout_seconds": row.get("timeout_seconds"),
        "last_run_at": row.get("last_run_at"),
        "last_success_at": row.get("last_success_at"),
        "last_error": row.get("last_error"),
        "error_count": row.get("error_count"),
        "total_runs": row.get("total_runs"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "next_run": row.get("next_run"),
        "locked_until": row.get("locked_until"),
        # 多形态字段（契约 B/D）
        "trigger_spec": spec,
        "actions": acts,
        "condition": row.get("condition"),
        "risk": row.get("risk"),
        "trigger_mode": row.get("trigger_mode") or spec.get("trigger_mode") or "edge",
        "remind_interval_sec": row.get("remind_interval_sec"),
        "confirm_mode": row.get("confirm_mode") or spec.get("confirm") or "bar_close",
        "priority": row.get("priority"),
        "max_fires_per_day": row.get("max_fires_per_day"),
        "cooldown_sec": row.get("cooldown_sec"),
        "fail_streak": row.get("fail_streak"),
        "last_fire_at": row.get("last_fire_at"),
        "user_id": row.get("user_id"),
        "owner_kind": row.get("owner_kind"),
        "schema_version": row.get("schema_version") or 1,
    }
    # notify 旧字段（alert 动作的推送配置投影）
    for a in acts:
        if str(a.get("type")) == "alert":
            d["notify"] = {"channels": a.get("channels") or ["browser"],
                           "targets": a.get("targets") or {},
                           "user_id": a.get("user_id") or 1}
            break
    # condition 兼容：JSON 文本 → 对象（旧行/工具面断言 dict）
    cond = d.get("condition")
    if isinstance(cond, str):
        try:
            d["condition"] = json.loads(cond)
        except Exception:                          # noqa: BLE001
            pass
    return d


def _fmt_dt(row: dict) -> dict:
    for k in ("last_run_at", "last_success_at", "created_at", "updated_at",
              "next_run", "locked_until", "last_fire_at"):
        v = row.get(k)
        if v and hasattr(v, "strftime"):
            row[k] = v.strftime("%Y-%m-%d %H:%M:%S")
    return row


# ═══════════════════════════════════════════════════════════════
#  CRUD
# ═══════════════════════════════════════════════════════════════

_INSERT_COLUMNS = (
    "name, user_id, owner_kind, schema_version, trigger_spec, \"condition\", "
    "actions, risk, trigger_mode, remind_interval_sec, confirm_mode, priority, "
    "one_shot, enabled, max_fires_per_day, cooldown_sec, description, session_id, "
    "misfire_grace_time, trading_days_only, timeout_seconds"
)


def _insert_job(*, name: str, spec: dict, actions: List[dict],
                condition=None, risk=None, one_shot: bool = False,
                enabled: bool = True, max_fires_per_day=None, cooldown_sec: int = 0,
                description=None, session_id=None, misfire_grace_time=None,
                trading_days_only: bool = False, timeout_seconds: int = 300,
                user_id=None, owner_kind: str = "user") -> int:
    from app.utils.db import get_db_connection
    cond_val = condition if isinstance(condition, str) or condition is None \
        else json.dumps(condition, ensure_ascii=False)
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute(f"""
            INSERT INTO qd_jobs ({_INSERT_COLUMNS})
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
        """, (name, user_id, owner_kind, int(spec.get("schema_version") or 1),
              json.dumps(spec, ensure_ascii=False), cond_val,
              json.dumps(actions, ensure_ascii=False),
              json.dumps(risk, ensure_ascii=False) if risk else None,
              spec.get("trigger_mode") or "edge",
              spec.get("remind_interval_sec"),
              spec.get("confirm") or "bar_close",
              int(spec.get("priority") or 5),
              bool(one_shot), bool(enabled), max_fires_per_day, int(cooldown_sec or 0),
              description, session_id, misfire_grace_time, bool(trading_days_only),
              int(timeout_seconds or 300)))
        row = cur.fetchone()
        conn.commit()
    return int(row["id"] if isinstance(row, dict) else row[0])


def _arm(job_id: int):
    """创建/更新后立即武装（失败不影响主流程，对账循环兜底）。"""
    try:
        from . import worker
        worker.schedule_job_from_db(job_id)
    except Exception as e:                          # noqa: BLE001
        logger.warning("[TaskRegistry] 调度注册失败(对账循环兜底): %s", e)


def _next_run_display(spec: dict) -> str:
    ttype = str(spec.get("type") or "cron")
    try:
        if ttype == "cron":
            nxt = _sched.next_fire_time(spec.get("cron") or "",
                                        datetime.now(TZ_CN), max_search_days=400)
            return nxt.strftime("%Y-%m-%d %H:%M") if nxt else "(表达式无效，不会执行)"
        if ttype == "once":
            return str(spec.get("at") or "")
        if ttype == "interval":
            return (datetime.now(TZ_CN)
                    + timedelta(seconds=int(spec.get("interval_sec") or 0))
                    ).strftime("%Y-%m-%d %H:%M")
    except Exception:                              # noqa: BLE001
        return "(计算失败)"
    return "(由数据/事件驱动)"


def create_job(data: Dict[str, Any]) -> Dict[str, Any]:
    """统一创建入口（REST 新/旧两种 body 与 Agent 工具共用）。

    新口径（契约 F）：{name, trigger_spec, condition?, actions, risk?, one_shot?, ...}
    旧口径（现状信封）：{name, cron_expr|at, mode, prompt|function_path, ...}
    """
    name = (data.get("name") or "").strip()
    if not name:
        return {"error": "任务名称不能为空"}
    description = (data.get("description") or "").strip() or None

    # ── trigger_spec：新 body 直接给；旧 body 由 cron_expr/at 归一化 ──
    spec_in = data.get("trigger_spec")
    if isinstance(spec_in, str):
        try:
            spec_in = json.loads(spec_in)
        except Exception:                          # noqa: BLE001
            return {"error": "trigger_spec 不是合法 JSON"}
    if spec_in:
        spec_v = validate_trigger_spec(spec_in)
    else:
        cron_expr = (data.get("cron_expr") or "").strip()
        at = (data.get("at") or "").strip()
        if at and not cron_expr:
            frag, parsed_one_shot = _parse_at_time(at)
            if not frag:
                return {"error": f"无法解析时间描述: '{at}'。支持格式: 14:45 / "
                                 f"tomorrow 09:25 / 2026-12-01 09:25 / 每天 9:00 / "
                                 f"每周一 9:00 / 每月1号 9:00 / 开盘期间,每5分钟"}
            spec_in = frag
            if parsed_one_shot:
                data = dict(data, one_shot=True)
        elif cron_expr:
            spec_in = {"type": "cron", "cron": cron_expr}
        else:
            return {"error": "必须提供 trigger_spec 或 cron_expr/at 参数"}
        spec_v = validate_trigger_spec(spec_in)
    if not spec_v.get("ok"):
        return {"error": spec_v.get("error")}
    spec = spec_v["spec"]

    # ── actions：新 body 直接给；旧 body 由 mode/prompt/function_path 归一化 ──
    acts = data.get("actions")
    if isinstance(acts, str):
        try:
            acts = json.loads(acts)
        except Exception:                          # noqa: BLE001
            return {"error": "actions 不是合法 JSON"}
    if not acts:
        mode = data.get("mode", "prompt")
        prompt = (data.get("prompt") or "").strip()
        function_path = (data.get("function_path") or "").strip()
        if mode == "function":
            acts = [{"type": "function", "function_path": function_path}]
        elif mode == "alert":
            return {"error": "alert 任务请提供 actions=[{type:alert,...}] 与 condition"
                             "（或使用 create_alert_job 工具）"}
        else:
            acts = [{"type": "agent_prompt", "prompt": prompt}]
    act_v = validate_actions(acts)
    if not act_v.get("ok"):
        return {"error": act_v.get("error")}
    actions = act_v["actions"]

    # ── 旧 body 的 prompt/function_path 必填校验（沿 create 现状口径）──
    if data.get("mode") == "prompt" and not (data.get("prompt") or "").strip() \
            and not any(str(a.get("type")) in ("agent_prompt", "prompt") and a.get("prompt")
                        for a in actions):
        return {"error": "prompt 模式需要提供 prompt"}
    if data.get("mode") == "function" and not (data.get("function_path") or "").strip():
        return {"error": "function 模式需要提供 function_path"}

    # ── F6 防线（fail-closed）──
    if spec.get("type") == "cron":
        guard_err = _guard_cron_expr(spec.get("cron") or "")
        if guard_err:
            return {"error": guard_err}

    # ── 旧 body 的 v2 新列类型校验（沿 create 现状口径）──
    timeout_seconds = data.get("timeout_seconds", 300)
    if type(timeout_seconds) is not int or timeout_seconds <= 0:
        return {"error": "timeout_seconds 必须是正整数"}
    misfire_grace_time = data.get("misfire_grace_time")
    if misfire_grace_time is not None and (
            type(misfire_grace_time) is not int or misfire_grace_time <= 0):
        return {"error": "misfire_grace_time 必须是正整数或 null"}

    one_shot = bool(data.get("one_shot", False)) or spec.get("type") == "once"
    condition = data.get("condition")
    if condition is not None and not isinstance(condition, (str, dict)):
        return {"error": "condition 必须是文本或对象"}

    try:
        job_id = _insert_job(
            name=name, spec=spec, actions=actions, condition=condition,
            risk=data.get("risk"), one_shot=one_shot,
            enabled=bool(data.get("enabled", True)),
            max_fires_per_day=data.get("max_fires_per_day"),
            cooldown_sec=int(data.get("cooldown_sec") or 0),
            description=description,
            session_id=(data.get("session_id") or "").strip() or None
            if isinstance(data.get("session_id"), str) else data.get("session_id"),
            misfire_grace_time=misfire_grace_time,
            trading_days_only=bool(data.get("trading_days_only", False)),
            timeout_seconds=timeout_seconds,
            user_id=data.get("user_id"),
            owner_kind=str(data.get("owner_kind") or "user"),
        )
    except Exception as e:                          # noqa: BLE001
        logger.error("[TaskRegistry] 创建任务失败: %s", e)
        return {"error": f"创建失败: {e}", "http_status": 500}

    _arm(job_id)
    logger.info("[TaskRegistry] 创建任务: id=%d name=%s spec=%s", job_id, name,
                {k: spec.get(k) for k in ("type", "cron", "at", "interval_sec")})
    return {
        "job_id": job_id,
        "id": job_id,
        "name": name,
        "cron_expr": spec.get("cron") or "",
        "at": spec.get("at"),
        "next_run": _next_run_display(spec),
        "one_shot": one_shot,
        "status": "created",
    }


def create_cron_job(name: str, prompt: str, cron_expr: str = "",
                    at: str = "", one_shot: bool = False,
                    description: str = "") -> Dict[str, Any]:
    """创建定时任务（Agent 工具面入口，语义同旧 cron_tools.create_cron_job）。"""
    return create_job({"name": name, "prompt": prompt, "cron_expr": cron_expr,
                       "at": at, "one_shot": one_shot, "description": description})


def create_alert_job(name: str, symbol: str, field: str, op: str, value: float,
                     at: str = "", cron_expr: str = "", one_shot: bool = True,
                     message: str = "", channels: str = "browser") -> Dict[str, Any]:
    """创建**条件告警**任务（命中才消费；零 LLM 成本判定，见 alert_eval）。"""
    if not name:
        return {"error": "告警名称不能为空"}
    if not symbol:
        return {"error": "标的代码不能为空"}
    err = _validate_alert_clause(field, op, value)
    if err:
        return {"error": err}

    if at and not cron_expr:
        frag, parsed_one_shot = _parse_at_time(at)
        if not frag:
            return {"error": f"无法解析时间描述: '{at}'"}
        spec_in = frag
        if parsed_one_shot:
            one_shot = True
    elif cron_expr:
        spec_in = {"type": "cron", "cron": cron_expr}
    else:
        return {"error": "必须提供 cron_expr 或 at 参数"}

    spec_v = validate_trigger_spec(spec_in)
    if not spec_v.get("ok"):
        return {"error": spec_v.get("error")}
    spec = spec_v["spec"]
    if spec.get("type") == "cron":
        guard_err = _guard_cron_expr(spec.get("cron") or "")
        if guard_err:
            return {"error": guard_err}

    condition = {"symbol": symbol.strip(), "field": field,
                 "op": op, "value": float(value)}
    ch_list = [c.strip() for c in (channels or "browser").split(",") if c.strip()]
    actions = [{"type": "alert", "channels": ch_list or ["browser"], "targets": {},
                "user_id": 1, "message": message or "",
                "summary": f"{symbol} {field} {op} {value}"}]

    one_shot = bool(one_shot) or spec.get("type") == "once"
    try:
        job_id = _insert_job(
            name=name, spec=spec, actions=actions, condition=condition,
            one_shot=one_shot,
            description=message or f"{symbol} {field} {op} {value}",
        )
    except Exception as e:                          # noqa: BLE001
        logger.error("[TaskRegistry] 创建告警失败: %s", e)
        return {"error": f"创建失败: {e}", "http_status": 500}

    _arm(job_id)
    logger.info("[TaskRegistry] 创建告警: id=%d name=%s cond=%s one_shot=%s",
                job_id, name, condition, one_shot)
    return {
        "job_id": job_id,
        "id": job_id,
        "name": name,
        "mode": "alert",
        "cron_expr": spec.get("cron") or "",
        "at": spec.get("at"),
        "next_run": _next_run_display(spec),
        "one_shot": one_shot,
        "condition": condition,
        "status": "created",
    }


def list_jobs(enabled_only: bool = False,
              include_disabled: bool = False) -> Dict[str, Any]:
    """列出任务。响应信封沿现状口径：{"jobs": [...], "total", "enabled"}。"""
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            if enabled_only:
                cur.execute("SELECT * FROM qd_jobs WHERE enabled = TRUE ORDER BY id")
            elif include_disabled:
                cur.execute("SELECT * FROM qd_jobs ORDER BY id")
            else:
                cur.execute("SELECT * FROM qd_jobs ORDER BY id")
            rows = cur.fetchall()
        jobs = [_fmt_dt(job_row_to_api(dict(r))) for r in rows]
        return {
            "jobs": jobs,
            "total": len(jobs),
            "enabled": sum(1 for j in jobs if j.get("enabled")),
        }
    except Exception as e:                          # noqa: BLE001
        logger.error("[TaskRegistry] 列表查询失败: %s", e)
        return {"error": f"查询失败: {e}", "http_status": 500}


def get_job_row(job_id: int) -> Optional[dict]:
    """取原始行（执行/内部用）。"""
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM qd_jobs WHERE id = %s", (job_id,))
            row = cur.fetchone()
        return dict(row) if row else None
    except Exception as e:                          # noqa: BLE001
        logger.error("[TaskRegistry] 读取任务 %s 失败: %s", job_id, e)
        return None


def get_job(job_id: int) -> Dict[str, Any]:
    row = get_job_row(job_id)
    if not row:
        return {"error": f"任务 {job_id} 不存在", "not_found": True}
    return {"job": _fmt_dt(job_row_to_api(row))}


def update_job(job_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
    """更新任务（白名单字段；mode/function_path/condition/name 沿 create 校验 ★ L8）。"""
    row = get_job_row(job_id)
    if not row:
        return {"error": f"任务 {job_id} 不存在", "not_found": True}

    spec = _spec_of_row(row)
    actions = _actions_of_row(row)
    cols: Dict[str, Any] = {}

    # ★ L8：空 name 报错而非落 NULL
    if "name" in data:
        name = (data.get("name") or "").strip()
        if not name:
            return {"error": "任务名称不能为空"}
        cols["name"] = name
    if "description" in data:
        cols["description"] = (data.get("description") or "").strip() or None

    # trigger 变更（旧字段 cron_expr/at 或新字段 trigger_spec）
    if "trigger_spec" in data or "cron_expr" in data or "at" in data:
        if "trigger_spec" in data:
            spec_in = data.get("trigger_spec")
            if isinstance(spec_in, str):
                try:
                    spec_in = json.loads(spec_in)
                except Exception:                  # noqa: BLE001
                    return {"error": "trigger_spec 不是合法 JSON"}
        else:
            cron_expr = (data.get("cron_expr") or "").strip()
            at = (data.get("at") or "").strip()
            if at and not cron_expr:
                frag, parsed_one_shot = _parse_at_time(at)
                if not frag:
                    return {"error": f"无法解析时间描述: '{at}'"}
                spec_in = frag
                if parsed_one_shot:
                    cols["one_shot"] = True
            else:
                spec_in = {"type": "cron", "cron": cron_expr}
        spec_v = validate_trigger_spec(spec_in)
        if not spec_v.get("ok"):
            return {"error": spec_v.get("error")}
        spec = spec_v["spec"]
        cols["trigger_spec"] = json.dumps(spec, ensure_ascii=False)
        cols["trigger_mode"] = spec.get("trigger_mode") or "edge"
        cols["remind_interval_sec"] = spec.get("remind_interval_sec")
        cols["confirm_mode"] = spec.get("confirm") or "bar_close"
        cols["priority"] = int(spec.get("priority") or 5)
        if spec.get("type") == "cron":
            guard_err = _guard_cron_expr(spec.get("cron") or "")
            if guard_err:
                return {"error": guard_err}

    # 动作变更（旧字段 mode/prompt/function_path 或新字段 actions）
    if "actions" in data or "mode" in data or "prompt" in data or "function_path" in data:
        if "actions" in data:
            acts = data.get("actions")
            if isinstance(acts, str):
                try:
                    acts = json.loads(acts)
                except Exception:                  # noqa: BLE001
                    return {"error": "actions 不是合法 JSON"}
        else:
            mode = data.get("mode",
                            _ACTION_MODE_MAP.get(str((actions[0] if actions else {}).get("type")),
                                                 "prompt"))
            # ★ L8：mode 沿 create 校验——非法 mode / function 缺路径不再拖到运行期
            if mode not in ("prompt", "function", "alert", "agent_prompt", "trade"):
                return {"error": f"mode 非法: {mode!r}"}
            prompt = data.get("prompt", (actions[0] if actions else {}).get("prompt") or "")
            function_path = data.get(
                "function_path",
                (actions[0] if actions else {}).get("function_path") or "")
            if mode in ("prompt", "agent_prompt"):
                if not (prompt or "").strip():
                    return {"error": "prompt 模式需要提供 prompt"}
                acts = [{"type": "agent_prompt", "prompt": prompt,
                         "session_id": row.get("session_id")}]
            elif mode == "function":
                if not (function_path or "").strip():
                    return {"error": "function 模式需要提供 function_path"}
                acts = [{"type": "function", "function_path": function_path}]
            else:
                acts = actions or [{"type": "agent_prompt", "prompt": prompt}]
        act_v = validate_actions(acts)
        if not act_v.get("ok"):
            return {"error": act_v.get("error")}
        actions = act_v["actions"]
        cols["actions"] = json.dumps(actions, ensure_ascii=False)

    if "condition" in data:
        cond = data.get("condition")
        if cond is not None and not isinstance(cond, (str, dict)):
            return {"error": "condition 必须是文本或对象"}
        cols["condition"] = cond if isinstance(cond, str) or cond is None \
            else json.dumps(cond, ensure_ascii=False)
    if "risk" in data:
        risk = data.get("risk")
        if risk is not None and not isinstance(risk, dict):
            return {"error": "risk 必须是对象"}
        cols["risk"] = json.dumps(risk, ensure_ascii=False) if risk else None

    for field in ("enabled", "one_shot", "trading_days_only"):
        if field in data:
            cols[field] = bool(data[field])
    for field in ("max_fires_per_day", "cooldown_sec", "misfire_grace_time",
                  "timeout_seconds"):
        if field in data:
            v = data[field]
            if v is not None and type(v) is not int:
                return {"error": f"{field} 必须是整数或 null"}
            if field in ("timeout_seconds",) and (v is None or v <= 0):
                return {"error": f"{field} 必须是正整数"}
            if field == "misfire_grace_time" and v is not None and v <= 0:
                return {"error": f"{field} 必须是正整数或 null"}
            cols[field] = v
    for field in ("trigger_mode", "remind_interval_sec", "confirm_mode", "priority",
                  "session_id"):
        if field in data:
            cols[field] = data[field]

    if not cols:
        return {"error": "没有要更新的字段"}

    cols["updated_at"] = datetime.now(TZ_CN)
    sets = ", ".join(f"{k} = %s" for k in cols)
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(f"UPDATE qd_jobs SET {sets} WHERE id = %s RETURNING id, enabled",
                        list(cols.values()) + [job_id])
            updated = cur.fetchone()
            conn.commit()
    except Exception as e:                          # noqa: BLE001
        logger.error("[TaskRegistry] 更新失败: %s", e)
        return {"error": f"更新失败: {e}", "http_status": 500}
    if not updated:
        return {"error": f"任务 {job_id} 不存在", "not_found": True}

    try:
        from . import worker
        if (updated.get("enabled") if isinstance(updated, dict) else updated[1]):
            worker.schedule_job_from_db(job_id)
        else:
            worker.unschedule_job(job_id)
    except Exception as e:                          # noqa: BLE001
        logger.warning("[TaskRegistry] 调度更新失败(对账循环兜底): %s", e)
    return {"status": "updated", "job_id": job_id}


def remove_job(job_id: int) -> Dict[str, Any]:
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM qd_jobs WHERE id = %s RETURNING id, name", (job_id,))
            row = cur.fetchone()
            conn.commit()
    except Exception as e:                          # noqa: BLE001
        logger.error("[TaskRegistry] 删除任务失败: %s", e)
        return {"error": f"删除失败: {e}", "http_status": 500}
    if not row:
        return {"error": f"任务 {job_id} 不存在", "not_found": True}
    try:
        from . import worker
        worker.unschedule_job(job_id)
    except Exception as e:                          # noqa: BLE001
        logger.warning("[TaskRegistry] 取消调度失败: %s", e)
    return {"status": "deleted", "job_id": job_id,
            "name": row.get("name") if isinstance(row, dict) else row[1]}


def toggle_job(job_id: int, enabled: bool) -> Dict[str, Any]:
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE qd_jobs SET enabled = %s, updated_at = NOW() "
                        "WHERE id = %s RETURNING id, name, enabled",
                        (bool(enabled), job_id))
            row = cur.fetchone()
            conn.commit()
    except Exception as e:                          # noqa: BLE001
        logger.error("[TaskRegistry] %s任务失败: %s",
                     "启用" if enabled else "禁用", e)
        return {"error": f"操作失败: {e}", "http_status": 500}
    if not row:
        return {"error": f"任务 {job_id} 不存在", "not_found": True}
    try:
        from . import worker
        if enabled:
            worker.schedule_job_from_db(job_id)
        else:
            worker.unschedule_job(job_id)
    except Exception as e:                          # noqa: BLE001
        logger.warning("[TaskRegistry] 调度更新失败: %s", e)
    return {"status": "toggled", "job_id": job_id,
            "name": row.get("name") if isinstance(row, dict) else row[1],
            "enabled": bool(enabled)}


# 旧工具面名字（app/agent/cron/cron_tools 的兼容导出面）
list_cron_jobs = list_jobs
remove_cron_job = remove_job
toggle_cron_job = toggle_job


def list_runs(job_id: Optional[int] = None, limit: int = 50) -> Dict[str, Any]:
    """运行史（契约 F：GET /jobs/<id>/runs 与 GET /runs 共用）。"""
    try:
        limit = max(1, min(int(limit or 50), 500))
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            if job_id:
                cur.execute("SELECT * FROM qd_job_runs WHERE job_id = %s "
                            "ORDER BY id DESC LIMIT %s", (job_id, limit))
            else:
                cur.execute("SELECT * FROM qd_job_runs ORDER BY id DESC LIMIT %s", (limit,))
            rows = cur.fetchall()
        runs = [_fmt_dt(dict(r)) for r in rows]
        return {"runs": runs, "total": len(runs), "job_id": job_id}
    except Exception as e:                          # noqa: BLE001
        logger.error("[TaskRegistry] 运行史查询失败: %s", e)
        return {"error": f"查询失败: {e}", "http_status": 500}


# ═══════════════════════════════════════════════════════════════
#  dry_run（条件历史回放）——P0 占位：校验由本模块做，回放由 B 注入
# ═══════════════════════════════════════════════════════════════


def dry_run(spec: Dict[str, Any], days: int = 30) -> Dict[str, Any]:
    """条件历史回放（设计 §13.3#9）。hook 由 B 工作流注入（components.set_dry_run_hook）。"""
    spec_v = validate_trigger_spec(spec or {})
    if not spec_v.get("ok"):
        return {"error": spec_v.get("error")}
    try:
        days = max(1, min(int(days or 30), 365))
    except (TypeError, ValueError):
        return {"error": "days 必须是 1~365 的整数"}
    hook = components.get_dry_run_hook()
    if hook is None:
        # 自装后备：条件回放引擎（adapters/dryrun_replay.py，集成F；早期
        # conditions/replay.py 已去重退役到 del/tasks_dedup_20261129/）——首个
        # 请求时懒安装，避免模块导入期副作用；装不上则如实报“不可用”不假装。
        try:
            from .adapters import dryrun_replay
            hook = dryrun_replay.install_hook()
        except Exception as e:                      # noqa: BLE001
            return {"triggers": [], "days": days,
                    "note": f"dry_run 回放引擎不可用: {type(e).__name__}: {e}"}
    try:
        out = hook(spec_v["spec"], days)
    except Exception as e:                          # noqa: BLE001
        return {"error": f"dry_run 回放失败: {type(e).__name__}: {e}"}
    return out if isinstance(out, dict) else {"triggers": out}


# ═══════════════════════════════════════════════════════════════
#  风控状态/规则（契约 F：admin）——P0 持久化 KV，规则语义由 C 的 risk 层演进
# ═══════════════════════════════════════════════════════════════


def get_risk_state() -> Dict[str, Any]:
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT key, value, updated_at FROM qd_risk_state ORDER BY key")
            rows = cur.fetchall()
        state = {}
        for r in rows:
            d = dict(r)
            v = d.get("value")
            if isinstance(v, str):
                try:
                    v = json.loads(v)
                except Exception:                  # noqa: BLE001
                    pass
            state[d.get("key")] = v
        return {"state": state, "total": len(state)}
    except Exception as e:                          # noqa: BLE001
        return {"error": f"查询失败: {e}", "http_status": 500}


def update_risk_rules(rules: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(rules, dict):
        return {"error": "rules 必须是对象"}
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO qd_risk_state (key, value, updated_at)
                VALUES ('rules', %s, NOW())
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """, (json.dumps(rules, ensure_ascii=False),))
            conn.commit()
        return {"status": "updated", "key": "rules"}
    except Exception as e:                          # noqa: BLE001
        return {"error": f"更新失败: {e}", "http_status": 500}
