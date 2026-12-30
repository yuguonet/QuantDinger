# -*- coding: utf-8 -*-
"""
Flask 壳 — 共用 agent.py 全局组件。

路由：
  POST /api/agent-v2/chat          — 普通对话（SSE 流式）
  POST /api/agent-v2/task          — 带工具调用的任务
  GET  /api/agent-v2/tools         — 列出可用工具
  GET  /api/agent-v2/skills        — 列出可用技能
  POST /api/agent-v2/stop          — 请求停止指定会话的当前任务
  GET  /api/agent-v2/health        — 健康检查
  GET  /api/agent-v2/info          — 配置信息

使用方式（2026-10-22：register_agent_routes/create_agent_blueprint 两个包装
函数零引用已删——活路径是 app/routes/agent_blueprint.py 直接 import 本蓝图）：
    from app.agent.flask_app import agent_v2_bp
    app.register_blueprint(agent_v2_bp)
"""
from __future__ import annotations

import json
import logging
import uuid

from flask import Blueprint, Response, jsonify, request

logger = logging.getLogger(__name__)

# Blueprint
agent_v2_bp = Blueprint("agent_v2", __name__, url_prefix="/api/agent-v2")


def _translate_agent_event(ev: dict) -> list:
    """agent 语义事件 -> 前端 wire 协议帧（按 type 分发）。

    前端 agent.js 的分发契约：node_start / node_done / progress /
    step_content / tool_start / tool_done / done / error。
    agent 侧以 kind 标记语义，在此翻译——保持前端契约不变。
    （2026-09-12 修复：原实现直接包 {"type":"event"}，与前端分发不匹配，
    过程事件被静默丢弃。）
    """
    kind = ev.get("kind")
    if kind == "action_step":
        # 步骤完成 -> 工具卡片（start+done 一对）
        n = ev.get("step_number")
        n = n if n is not None else "?"
        tools = ev.get("tools") or []
        tool_id = "step_%s" % n
        if tools:
            disp = "步骤 %s · %s" % (n, "、".join(str(t) for t in tools[:3]))
        else:
            disp = "分析步骤 %s" % n
        info = ""
        for _ln in str(ev.get("code_action") or "").splitlines():
            _ln = _ln.strip()
            if _ln and not _ln.startswith("#") and not _ln.startswith("```"):
                info = _ln[:60]
                break
        frames = [{"type": "tool_start", "tool": tool_id,
                   "display_name": disp, "info": info}]
        done_ev = {"type": "tool_done", "tool": tool_id,
                   "success": not ev.get("error")}
        if ev.get("error"):
            done_ev["recovery"] = str(ev.get("error"))[:160]
        frames.append(done_ev)
        return frames
    if kind in ("node_start", "node_done"):
        return [{"type": kind, "node": ev.get("node"), "label": ev.get("label")}]
    if kind == "node_error":
        label = ev.get("label") or ev.get("node") or "节点"
        return [{"type": "progress", "message": "⚠ %s 执行异常，正在恢复" % label}]
    if kind == "step_content":
        return [{"type": "step_content", "content": ev.get("content")}]
    if kind == "progress":
        return [{"type": "progress", "message": ev.get("message")}]
    # 未知事件原样透传（向前兼容）
    return [{"type": "event", **ev}]


def _sse_stream(message: str, session_id: str, timeout: int = 300):
    """SSE 生成器（2026-09-11 重写）：过程事件真流式。

    机制：event_cb 把 agent 过程事件（节点生命周期/工具步骤）入队；
    本生成器 0.3s 粒度排空队列 yield 给前端，15s 无事件发心跳注释行保活
    （防 nginx/代理空闲断连）。future 完成后补排残余事件，最后发 done
    （content=AgentResponse.content，与前端 onDone 契约一致）。
    前端 agent.js 已实现 node/tool/step/progress 全部回调，事件契约不变。
    """
    import queue as _queue
    from .message_queue import submit

    ev_queue: _queue.Queue = _queue.Queue()

    def _event_cb(ev: dict):
        """agent 线程 -> SSE 通道的唯一入口。绝不抛异常、绝不阻塞。"""
        try:
            for _frame in _translate_agent_event(ev):
                ev_queue.put(_frame, timeout=1)
        except Exception as _e:
            # 流式通道故障不影响主任务；留 debug 日志便于排查（原 pass 零可观测）
            logger.debug("[SSE] event_cb 投递失败: %s", _e)

    future = submit(message, session_id=session_id, timeout=timeout, event_cb=_event_cb)

    # 硬超时（卡死事故防线）：worker 可能被卡死（调试器挂起/底层调用永久阻塞），
    # future 永不 done → 原实现无限心跳、前端永久转圈。到点必须发终帧收尾。
    import os as _os
    import time as _time
    _t0 = _time.monotonic()
    # （fail-safe）非数字 env 会让 float() 在生成器内抛错,
    # Flask Response 对生成器内异常返回 500 可接受但不友好。统一 fail-safe。
    try:
        _extra = float((_os.getenv("SSE_HARD_TIMEOUT_EXTRA") or "600").strip() or "600")
    except (TypeError, ValueError):
        logger.warning("[SSE] SSE_HARD_TIMEOUT_EXTRA 非数字(%r),回落 600",
                       _os.getenv("SSE_HARD_TIMEOUT_EXTRA"))
        _extra = 600.0
    _hard_limit = timeout + _extra

    ticks = 0
    while True:
        try:
            ev = ev_queue.get(timeout=0.3)
            yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            continue
        except _queue.Empty:
            pass
        if future.done():
            # 排空残余事件再收尾（事件与 done 可能乱序到达队列）
            while True:
                try:
                    ev = ev_queue.get_nowait()
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                except _queue.Empty:
                    break
            break
        if _time.monotonic() - _t0 > _hard_limit:
            logger.error("[SSE] 硬超时触发: session=%s 已等待 %.0fs 仍未完成，判定 worker 卡死",
                         session_id, _time.monotonic() - _t0)
            # P1-3（2026-12-14）：SSE 收尾后仍留孤儿 run 烧 token——置停止位让
            # worker 在下一个步/工具边界协作自停（与 cli/message_queue 同链路）。
            try:
                from app.agent.message_queue import request_stop
                request_stop(session_id)
            except Exception:
                pass
            yield f"data: {json.dumps({'type': 'error', 'message': '处理超时：任务长时间无响应，已停止等待。请重试；若连续出现请重启后端服务。'}, ensure_ascii=False)}\n\n"
            return
        ticks += 1
        if ticks >= 50:  # 0.3s * 50 = 15s 心跳
            yield ": ping\n\n"
            ticks = 0

    try:
        result = future.result(timeout=1)
        yield f"data: {json.dumps({'type': 'done', 'content': result, 'session_id': session_id}, ensure_ascii=False)}\n\n"
    except Exception as exc:
        logger.error("Agent 异常: %s", exc, exc_info=True)
        # 超时文案：asyncio.wait_for 抛出的 TimeoutError 其 str 为空，
        # 前端只能拿到空错误；这里给出可读说明（阶段模式长任务被服务端等待上限截断）
        if isinstance(exc, TimeoutError):
            _err_msg = "处理超时：任务耗时超过服务端等待上限（%ss），请重试；长任务建议缩小范围" % timeout
        else:
            _err_msg = str(exc) or "服务端处理异常"
        yield f"data: {json.dumps({'type': 'error', 'message': _err_msg}, ensure_ascii=False)}\n\n"


# 路由


@agent_v2_bp.route("/health", methods=["GET"])
def health():
    try:
        from .agent import settings, skills
        return jsonify({
            "status": "ok",
            "version": settings.version,
            "env": settings.env,
            "skills": len(skills),
        })
    except Exception as e:
        return jsonify({"status": "error", "error": str(e)}), 500


@agent_v2_bp.route("/info", methods=["GET"])
def info():
    try:
        from .agent import settings, skills
        return jsonify({
            "version": settings.version,
            "env": settings.env,
            "llm": {"provider": settings.llm.provider, "qd_provider": settings.llm.qd_provider, "model": settings.llm.model},
            "skills_count": len(skills),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@agent_v2_bp.route("/tools", methods=["GET"])
def list_tools():
    return jsonify({"total": 0, "tools": [],
                    "note": "工具见 [工具地图]/[工具目录]（域工具用 code_call 的 tools.<name>）"})


@agent_v2_bp.route("/skills", methods=["GET"])
def list_skills():
    try:
        from .agent import skills
        return jsonify({"total": len(skills), "skills": skills.list_skills()})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _resolve_user_ns() -> str:
    """多用户上下文命名空间（2026-09-11）。

    JWT 有效 -> "user:<id>"；否则回退 "anon:<ip>"。
    session_id 最终形如 "user:3:session_xxx"，memory/事件总线/trace 全链路按此 key
    隔离 —— 上下文在后端按用户隔离，前端仅缓存显示层。
    """
    try:
        from app.utils.auth import verify_token
        auth = (request.headers.get("Authorization") or request.headers.get("token") or "").strip()
        token = auth[7:] if auth.lower().startswith("bearer ") else auth
        if token:
            payload = verify_token(token)
            if payload and payload.get("user_id") is not None:
                return f"user:{payload['user_id']}"
    except Exception:
        pass
    return f"anon:{request.remote_addr or 'unknown'}"


@agent_v2_bp.route("/chat", methods=["POST"])
def chat():
    """普通对话（SSE）。TaskAgent 内部决定是否调用工具。"""
    try:
        data = request.get_json() or {}
        message = data.get("message", "").strip()
        session_id = data.get("session_id") or str(uuid.uuid4())
        # 多用户隔离：按 JWT user_id 加命名空间前缀
        session_id = f"{_resolve_user_ns()}:{session_id}"
        if not message:
            return jsonify({"error": "message 不能为空"}), 400

        return Response(
            # 普通对话 SSE 硬超时：原 120s 过短（LLM + 工具链易触发），与 _sse_stream 默认(300)对齐；
            # 注意 _sse_stream 另有 SSE_HARD_TIMEOUT_EXTRA(默认+600s) 兜底，不会在 300s 被强杀。
            _sse_stream(message, session_id, timeout=600),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@agent_v2_bp.route("/task", methods=["POST"])
def task():
    """带工具调用的任务（SSE）。"""
    try:
        data = request.get_json() or {}
        message = data.get("message", "").strip()
        session_id = data.get("session_id") or str(uuid.uuid4())
        # 多用户隔离：按 JWT user_id 加命名空间前缀
        session_id = f"{_resolve_user_ns()}:{session_id}"
        if not message:
            return jsonify({"error": "message 不能为空"}), 400

        return Response(
            # 阶段模式实测：完整多阶段管线 7~10 分钟，300s 常在收尾前截断
        _sse_stream(message, session_id, timeout=900),  # 600→900 与 CLI/wall 对齐
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@agent_v2_bp.route("/stop", methods=["POST"])
def stop():
    """请求停止指定会话当前正在执行的任务（S8，2026-09-19）。

    与 CLI Ctrl+C / Cron 共用 `message_queue.request_stop()`——跨终端立即停止。
    session_id 需与 chat/task 入队时一致（带用户命名空间前缀，如 "user:3:session_xxx"）。
    为兼容前端是否携带前缀两种情形，带前缀与不带前缀两种写法都接受。

    ⚠️ 安全边界：停止范围**只允许落在当前调用者自己的命名空间内**。
    早期实现会「原样」把任意 session_id 投给 request_stop ⇒ 只要知道他人
    完整的命名空间键（"user:5:xxx"），就能停掉对方正在跑的任务或定时任务。
    """
    try:
        data = request.get_json(silent=True) or {}
        session_id = (data.get("session_id") or "").strip()
        if not session_id:
            return jsonify({"error": "session_id 不能为空"}), 400
        from .message_queue import request_stop
        ns = _resolve_user_ns()
        # 只在本用户命名空间内解析：已带本用户前缀就直接用，否则补上前缀。
        # 带**他人**前缀的键一律拒绝（不原样投递）。
        if session_id.startswith(f"{ns}:"):
            target = session_id
        else:
            target = f"{ns}:{session_id}"
        request_stop(target)
        return jsonify({"ok": True, "session_id": target})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


