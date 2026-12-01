# -*- coding: utf-8 -*-
"""
Cron Jobs API — 多形态任务调度 REST 接口（薄路由，业务在 app/tasks/registry）

作用：任务 CRUD / 手动触发 / 运行史 / dry-run 占位 / health / 风控状态 / SSE。
     改造要点（多形态任务调度 P0，2026-11-28）：
       · 业务全部改调 `app.tasks.registry`（qd_jobs/qd_job_runs，契约 B/D）；
       · 每个端点同时挂在**现状口径** `/api/agent/cron/*`（旧前端 api/cron.js）
         与**契约 F** `/api/cron/*`（新前端 api/task.js）两个前缀下——
         蓝图不设 url_prefix、规则写绝对路径（health_bp 同款做法），
         无需改动 app/routes/__init__.py 的注册；
       · 响应信封保持现状口径：{jobs,total,enabled} / {id,status:"created"} /
         {status:"updated"} / {status:"deleted"} / {error:"..."}；
       · ★ M5：手动触发走 worker.execute_manual_job，按任务自身模式走完整管线
         （alert 任务照常告警判定+推送，不再被 force_mode 按 prompt 烧 LLM）；
       · ★ L8：update 沿 create 校验 mode/function_path/condition/name（在
         registry.update_job 内收口）。

契约 F 端点对照（多形态任务调度_接口契约_v1.md §F）：
  GET    /jobs?include_disabled=1   POST /jobs        GET|PATCH|DELETE /jobs/<id>
  POST   /jobs/<id>/toggle          POST /jobs/<id>/run（旧名 /trigger 保留）
  GET    /jobs/<id>/runs            GET  /runs?job_id=&limit=
  POST   /jobs/dry-run              GET  /sse         GET /health
  GET    /risk/state                PATCH /risk/rules

来源：OpenClaw assistant / 后端A·多形态任务调度 P0 / 2026-11-28
"""
from __future__ import annotations

import json
import logging
import queue
import threading
from datetime import datetime

from flask import Blueprint, Response, jsonify, request

logger = logging.getLogger(__name__)

#: 不设 url_prefix：规则写绝对路径，同一视图挂两个前缀（现状 + 契约 F）
cron_bp = Blueprint('cron', __name__)

_PREFIXES = ("/api/agent/cron", "/api/cron")


def _route(rule: str, *methods: str):
    """把同一视图注册到两个前缀下（旧前端 /api/agent/cron，契约 F /api/cron）。"""
    def deco(fn):
        for p in _PREFIXES:
            cron_bp.add_url_rule(p + rule, endpoint=fn.__name__,
                                 view_func=fn, methods=list(methods))
        return fn
    return deco


def _err(res: dict):
    """registry 的错误信封 → HTTP 响应（{error} 口径不变）。"""
    code = res.get("http_status") or (404 if res.get("not_found") else 400)
    return jsonify({"error": res.get("error", "unknown error")}), code


# ── SSE（保留现有 subscribe 语义；health.py 的 /api/cron/events 复用本生成器）──

def sse_stream():
    """SSE 事件生成器（`data: {json}\n\n`；30s 心跳保保活）。"""
    from app.tasks import worker
    q = worker.subscribe()
    try:
        yield f"data: {json.dumps({'type': 'connected', 'timestamp': datetime.now().isoformat()}, ensure_ascii=False)}\n\n"
        while True:
            try:
                event = q.get(timeout=30)
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            except queue.Empty:
                yield ": heartbeat\n\n"
    except GeneratorExit:
        pass
    finally:
        worker.unsubscribe(q)


@_route("/sse", "GET")
def cron_sse():
    """SSE 实时推送任务执行事件（契约 F：GET /api/cron/sse）。"""
    return Response(
        sse_stream(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


# ── 列表 ──────────────────────────────────────────────────

@_route("/jobs", "GET")
def list_jobs():
    """任务列表。契约 F：?include_disabled=1 含停用任务。信封沿现状口径。"""
    from app.tasks import registry
    include_disabled = str(request.args.get("include_disabled", "")) in ("1", "true", "True")
    res = registry.list_jobs(include_disabled=include_disabled)
    if res.get("error"):
        return _err(res)
    return jsonify({"jobs": res["jobs"], "total": res["total"], "enabled": res["enabled"]})


# ── 创建 ──────────────────────────────────────────────────

@_route("/jobs", "POST")
def create_job():
    """创建任务。body 支持两种口径（registry.create_job 归一化）：
    旧：{name, cron_expr|at, mode, prompt|function_path, session_id, ...}
    新（契约 F）：{name, trigger_spec, condition, actions, risk, ...}
    """
    from app.tasks import registry
    data = request.get_json() or {}
    res = registry.create_job(data)
    if res.get("error"):
        return _err(res)
    return jsonify({"id": res["id"], "status": "created"}), 201


# ── 详情 / 更新 / 删除 ────────────────────────────────────

@_route("/jobs/<int:job_id>", "GET")
def get_job_detail(job_id):
    """任务详情（契约 F）。"""
    from app.tasks import registry
    res = registry.get_job(job_id)
    if res.get("error"):
        return _err(res)
    return jsonify(res["job"])


@_route("/jobs/<int:job_id>", "PUT", "PATCH")
def update_job(job_id):
    """更新任务（白名单字段；mode/function_path/condition/name 沿 create 校验）。"""
    from app.tasks import registry
    data = request.get_json() or {}
    res = registry.update_job(job_id, data)
    if res.get("error"):
        return _err(res)
    return jsonify({"status": "updated"})


@_route("/jobs/<int:job_id>", "DELETE")
def delete_job(job_id):
    from app.tasks import registry
    res = registry.remove_job(job_id)
    if res.get("error"):
        return _err(res)
    return jsonify({"status": "deleted"})


# ── 启停 / 手动触发 ───────────────────────────────────────

@_route("/jobs/<int:job_id>/toggle", "POST")
def toggle_job(job_id):
    """启用/停用（契约 F：body {enabled: bool}）。"""
    from app.tasks import registry
    data = request.get_json() or {}
    if "enabled" not in data:
        return jsonify({"error": "缺少 enabled 字段"}), 400
    res = registry.toggle_job(job_id, bool(data["enabled"]))
    if res.get("error"):
        return _err(res)
    return jsonify({"status": "toggled", "job_id": job_id, "enabled": bool(data["enabled"])})


@_route("/jobs/<int:job_id>/run", "POST")
@_route("/jobs/<int:job_id>/trigger", "POST")     # 旧前端 api/cron.js 的手动触发名
def run_job(job_id):
    """手动触发任务（契约 F：POST /jobs/<id>/run）。

    ★ M5：走 worker.execute_manual_job —— 按任务自身模式走完整管线（alert 任务
    做告警判定+推送），不再 force_mode="prompt" 把条件文本烧给 LLM。
    """
    from app.tasks import registry, worker
    row = registry.get_job_row(job_id)
    if not row:
        return jsonify({"error": f"任务 {job_id} 不存在"}), 404
    t = threading.Thread(target=worker.execute_manual_job, args=(row,), daemon=True,
                         name=f"task-manual-{job_id}")
    t.start()
    return jsonify({"status": "triggered", "job_id": job_id, "name": row.get("name")})


# ── 运行史 ────────────────────────────────────────────────

@_route("/jobs/<int:job_id>/runs", "GET")
def job_runs(job_id):
    from app.tasks import registry
    limit = request.args.get("limit", 50)
    res = registry.list_runs(job_id=job_id, limit=limit)
    if res.get("error"):
        return _err(res)
    return jsonify({"runs": res["runs"], "total": res["total"], "job_id": job_id})


@_route("/runs", "GET")
def global_runs():
    """全局运行史（跨进程真源 runs 表；SSE 断流时前端降级轮询此端点）。"""
    from app.tasks import registry
    job_id = request.args.get("job_id", type=int)
    limit = request.args.get("limit", 50)
    res = registry.list_runs(job_id=job_id, limit=limit)
    if res.get("error"):
        return _err(res)
    return jsonify({"runs": res["runs"], "total": res["total"], "job_id": job_id})


# ── 条件历史回放 dry-run（设计 §13.3#9）──────────────────
# 集成F（2026-11-29）：P0 占位已换为 B 条件引擎的真实回放（app/tasks/adapters/
# dryrun_replay.py：dsl.compile_expr/IndicatorEngine 逐 bar 回放 + edge/level
# 语义），经 components.set_dry_run_hook 注入、registry.dry_run 校验后调用。
# body：{spec, condition?, days}（condition 并入 spec 交 hook；契约 F 的
# {spec, days} 口径不变）。无历史数据返回可解释空结果 + reason，不炸端点。

@_route("/jobs/dry-run", "POST")
def dry_run():
    from app.tasks import registry
    data = request.get_json() or {}
    spec = data.get("spec") or {}
    if isinstance(spec, dict) and data.get("condition") is not None:
        spec = dict(spec)
        spec.setdefault("condition", data.get("condition"))
    try:
        from app.tasks.adapters.dryrun_replay import install_hook
        install_hook()          # 幂等；失败时 registry 的占位分支兑底
    except Exception as e:                         # noqa: BLE001
        logger.warning("dry-run 回放引擎未就绪（降级为占位响应）: %s", e)
    res = registry.dry_run(spec, data.get("days", 30))
    if res.get("error"):
        return _err(res)
    return jsonify(res)


# ── health（设计 §13.3#12 观测指标；B/C 的观测经 components 注入）──

@_route("/health", "GET")
def cron_health():
    """调度引擎健康：任务/武装数、24h 运行统计、组件注入状态、扩展观测。"""
    from app.tasks import components, registry, worker
    try:
        scheduled = worker.get_scheduled_jobs()
        jobs = registry.list_jobs()
        runs = registry.list_runs(limit=500)
        stat: dict = {}
        for r in (runs.get("runs") or []):
            stat[r.get("status")] = stat.get(r.get("status"), 0) + 1
        obs: dict = {}
        for provider in components.get_health_providers():
            try:
                obs.update(provider() or {})
            except Exception as e:                     # noqa: BLE001
                obs.setdefault("provider_errors", []).append(str(e))
        return jsonify({
            "status": "healthy",
            "scheduled_count": len(scheduled),
            "total_jobs": jobs.get("total", 0),
            "enabled_jobs": jobs.get("enabled", 0),
            "scheduled_jobs": scheduled,
            "runs_status": stat,
            "components": components.component_status(),
            "obs": obs,
            "timestamp": datetime.now().isoformat(),
        })
    except Exception as e:                             # noqa: BLE001
        return jsonify({"error": str(e)}), 500


# ── 风控状态/规则（契约 F；admin 权限裁定待 §12.2，当前无鉴权与现状一致）──

@_route("/risk/state", "GET")
def risk_state():
    from app.tasks import registry
    res = registry.get_risk_state()
    if res.get("error"):
        return _err(res)
    return jsonify(res)


@_route("/risk/rules", "PATCH")
def risk_rules():
    """风控规则更新（body 整体写入 rules 键；reset_circuit_breaker 等语义键
    由 C 的 risk 层消费——契约只有这一个写入口）。"""
    from app.tasks import registry
    data = request.get_json() or {}
    res = registry.update_risk_rules(data)
    if res.get("error"):
        return _err(res)
    return jsonify({"status": "updated", "key": "rules"})
