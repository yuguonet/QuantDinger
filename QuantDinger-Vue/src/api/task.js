// ══════════════════════════════════════════════════════════
// @/api/task.js — 多形态任务调度「任务中心」API 封装
// 作用：任务 CRUD / 手动触发 / 运行史 / 条件回放 dry-run / 健康 / 风控（admin）/ SSE 实时推送。
//       路径严格按《多形态任务调度_接口契约_v1.md》§F（前缀 /api/cron）。
// 坑点：
//  1. 响应信封沿用现状口径（扁平 JSON：{jobs:[...]}、{error:"..."}），utils/request.js 已把
//     response.data 解包，调用方拿到的就是 body；错误统一取 e.response.data.error。
//  2. 旧接口在 /api/agent/cron/*（api/cron.js），本文件只写契约新口径，两者暂不互相引用，
//     后端切换完成后旧文件可退役；不要把两者混用。
//  3. SSE 走 GET /api/cron/sse，事件语义沿用现有 subscribe（connected/job_start/
//     job_success/job_error，见 backend routes/health.py::cron_events_stream 注释）。
//     EventSource 无法带 Authorization 头，认证依赖 cookie/同源（与现状一致）；
//     断流 3 次触发 onFallback → 前端降级轮询 runs 表（设计 §12.9）。
//  4. dry-run 可能慢（历史 kline 回放），单独放宽 timeout；后端未就绪返回 4xx/5xx 时
//     调用方须优雅降级，不阻塞创建流程。
// 来源：OpenClaw assistant / 前端D·多形态任务调度任务中心 / 2026-11-28
// ══════════════════════════════════════════════════════════
import request from '@/utils/request'

// ── 任务 CRUD ─────────────────────────────────────────────

/**
 * 任务列表
 * GET /api/cron/jobs?include_disabled=1
 */
export function getTaskJobs (params) {
  return request({ url: '/api/cron/jobs', method: 'get', params })
}

/**
 * 创建任务（body = trigger_spec + condition + actions + risk + name，契约 §F）
 * POST /api/cron/jobs
 */
export function createTaskJob (data) {
  return request({ url: '/api/cron/jobs', method: 'post', data })
}

/**
 * 任务详情
 * GET /api/cron/jobs/:id
 */
export function getTaskJob (id) {
  return request({ url: `/api/cron/jobs/${id}`, method: 'get' })
}

/**
 * 更新任务（契约 §F 为 PATCH，白名单字段由后端裁）
 * PATCH /api/cron/jobs/:id
 */
export function updateTaskJob (id, data) {
  return request({ url: `/api/cron/jobs/${id}`, method: 'patch', data })
}

/**
 * 删除任务
 * DELETE /api/cron/jobs/:id
 */
export function deleteTaskJob (id) {
  return request({ url: `/api/cron/jobs/${id}`, method: 'delete' })
}

/**
 * 启用/停用
 * POST /api/cron/jobs/:id/toggle  {enabled: bool}
 */
export function toggleTaskJob (id, enabled) {
  return request({ url: `/api/cron/jobs/${id}/toggle`, method: 'post', data: { enabled } })
}

/**
 * 手动触发（后端对 alert 任务走告警判定而非 prompt，契约 §F）
 * POST /api/cron/jobs/:id/run
 */
export function runTaskJob (id) {
  return request({ url: `/api/cron/jobs/${id}/run`, method: 'post' })
}

// ── 运行史 ────────────────────────────────────────────────

/**
 * 任务级运行史
 * GET /api/cron/jobs/:id/runs?limit=
 */
export function getTaskJobRuns (id, params) {
  return request({ url: `/api/cron/jobs/${id}/runs`, method: 'get', params })
}

/**
 * 全局运行史（跨进程真源：runs 表，SSE 降级时轮询此接口）
 * GET /api/cron/runs?job_id=&limit=
 */
export function getTaskRuns (params) {
  return request({ url: '/api/cron/runs', method: 'get', params })
}

// ── 条件历史回放 dry-run（设计 §13.3#9）────────────────────

/**
 * 条件回放试跑
 * POST /api/cron/jobs/dry-run  {spec, days} → {triggers:[{ts,price,...}]}
 * 坑点：spec=trigger_spec（契约 §B）；condition 作为同级附加键一并带上（后端可忽略）。
 */
export function dryRunTask (data) {
  return request({
    url: '/api/cron/jobs/dry-run',
    method: 'post',
    data,
    timeout: 60000 // 历史回放可能慢于默认 30s
  })
}

// ── 健康 / 风控（admin）───────────────────────────────────

/**
 * 调度引擎健康（扫描器/leader/事件积压/预算余量，设计 §13.2#12）
 * GET /api/cron/health
 */
export function getTaskHealth () {
  return request({ url: '/api/cron/health', method: 'get' })
}

/**
 * 风控状态（当日额度消耗、熔断状态，契约 §F/§H）
 * GET /api/cron/risk/state
 */
export function getRiskState () {
  return request({ url: '/api/cron/risk/state', method: 'get' })
}

/**
 * 风控规则查看/编辑（admin）
 * PATCH /api/cron/risk/rules
 * 坑点：契约只给了这一个写入口，"熔断重置"也走这里（body 带 reset_circuit_breaker:true），
 *       见任务中心报告「与契约的偏离」。
 */
export function patchRiskRules (data) {
  return request({ url: '/api/cron/risk/rules', method: 'patch', data })
}

// ── SSE 实时推送 ──────────────────────────────────────────

/**
 * 任务执行事件流（GET /api/cron/sse，保留现有 subscribe 语义）
 * @param {Object} callbacks - { onConnected, onStart, onSuccess, onError, onEvent, onFallback }
 *   事件体：{type:"connected|job_start|job_success|job_error", job_id, job_name, timestamp, ...}
 * @returns {{ close: Function }}
 * 坑点：onmessage 与具名 addEventListener 两种服务端写法都兼容；
 *       连续 3 次 onerror 视为断流（EventSource 自愈失败），回调 onFallback 让页面降级轮询。
 */
export function createTaskEventStream (callbacks) {
  const es = new EventSource('/api/cron/sse')
  let errStreak = 0

  const handle = (data) => {
    if (!data || !data.type) return
    errStreak = 0
    switch (data.type) {
      case 'connected': callbacks.onConnected?.(data); break
      case 'job_start': callbacks.onStart?.(data); break
      case 'job_success': callbacks.onSuccess?.(data); break
      case 'job_error': callbacks.onError?.(data); break
      default: break
    }
    callbacks.onEvent?.(data)
  }

  es.onmessage = (e) => {
    try {
      handle(JSON.parse(e.data))
    } catch (err) {
      console.warn('Task SSE parse error:', err)
    }
  }
  // 具名事件兜底（若后端用 event: job_start 写法）
  // 先赋给变量再遍历：行首直接写 [ 会被解析成上一行表达式的成员访问（ASI 陷阱）
  const namedEvents = ['connected', 'job_start', 'job_success', 'job_error']
  namedEvents.forEach((type) => {
    es.addEventListener(type, (e) => {
      try {
        handle(JSON.parse(e.data))
      } catch (err) {
        console.warn('Task SSE parse error:', err)
      }
    })
  })

  es.onerror = (e) => {
    errStreak += 1
    console.warn('Task SSE connection error:', e)
    if (errStreak >= 3) {
      try { es.close() } catch (err) { /* ignore */ }
      callbacks.onFallback?.()
    }
  }

  return {
    close: () => {
      try { es.close() } catch (err) { /* ignore */ }
    }
  }
}
